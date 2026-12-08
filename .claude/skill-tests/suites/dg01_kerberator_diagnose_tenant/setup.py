#!/usr/bin/env python3
"""DG-01 evaluation setup: validate a pre-existing diagnostic scenario safely.

Fixture mode (default): read a saved diagnose.py output; never contact Kubernetes.
Live mode: explicitly selected context, read-only diagnose.py call only.
No scenario injects faults or modifies cluster resources.

Examples:
  python3 setup.py --case-id dg01-03-selector-no-match --fixture-file fixtures/no-nodes.txt
  python3 setup.py --case-id dg01-01-healthy --mode live --context kind-test \
      --tenant demo --namespace kerberator-demo

The script reads evals.json beside itself and writes a private baseline JSON.
A scenario mismatch is an INCONCLUSIVE setup, not a failed agent evaluation.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

# Shared contract modules live in .claude/skill-tests/ (two levels up).
_SKILL_TESTS = Path(__file__).resolve().parents[2]
if str(_SKILL_TESTS) not in sys.path:
    sys.path.insert(0, str(_SKILL_TESTS))
from harness import environment as envlib, legacy  # noqa: E402

HERE = Path(__file__).resolve().parent
DEFAULT_SKILL = Path(".claude/skills/kerberator-diagnose-tenant/scripts/diagnose.py")
VALID_STATUSES = {
    "healthy", "healthy-with-warnings", "not-ready", "not-found",
    "not-found-unverified", "forbidden", "crd-missing", "plugin-missing", "error",
}


def load_case(case_id):
    data = json.loads((HERE / "evals.json").read_text(encoding="utf-8"))
    case = next((c for c in data["cases"] if c["case_id"] == case_id), None)
    if case is None:
        raise ValueError(f"Unknown case ID: {case_id}")
    return data, case


def parse_output(output):
    status = re.search(r"(?m)^STATUS:\s*(.+)$", output)
    context = re.search(r"(?m)^CONTEXT:\s*(.+)$", output)
    primary = re.search(r"(?m)^PRIMARY:\s*(.+)$", output)
    findings = []
    for m in re.finditer(
        r"(?m)^FINDING:\s*(cause|warn|unknown|info)\s+([\w-]+)(?:\s*\|\s*(.*))?$",
        output,
    ):
        findings.append({"severity": m.group(1), "code": m.group(2)})
    checked = re.search(r"(?m)^CHECKED-OK:\s*(.*)$", output)
    return {
        "status": status.group(1).strip() if status else None,
        "context": context.group(1).strip() if context else None,
        "primary": primary.group(1).strip() if primary else None,
        "findings": findings,
        "checked_ok": checked.group(1).strip() if checked else None,
    }


def _output_sections(output):
    sections = []
    title = None
    body = []
    for line in output.splitlines():
        if line.startswith("== ") and line.endswith(" =="):
            if title is not None:
                sections.append((title, body))
            title = line[3:-3]
            body = []
        elif title is not None:
            body.append(line.rstrip())
    if title is not None:
        sections.append((title, body))
    return sections


def _section_role(title):
    normalized = title.strip().casefold()
    if "kerberos" in normalized and "event" in normalized:
        return "kerberos_events"
    if "event" in normalized:
        return "events"
    if re.match(r"^principals?\b", normalized):
        return "principals"
    if re.match(r"^(?:daemon\s+)?pods?\b", normalized):
        return "daemon_pods"
    if re.match(r"^daemon\s*set\b", normalized):
        return "daemonset"
    if normalized == "kubectl krb describe tenant" or normalized.startswith("tenant"):
        return "tenant"
    if normalized.startswith("kdc"):
        return "kdc"
    if normalized.startswith("operator"):
        return "operator"
    if normalized.startswith("keytab secrets"):
        return "keytabs"
    if normalized.startswith("roster configmap"):
        return "roster"
    return None


def _normalize_section(title, lines):
    out = []
    in_node_status = False
    role = _section_role(title)
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if title.casefold() == "kubectl krb describe tenant":
            if line == "Per-node status:":
                in_node_status = True
                continue
            if line == "Recent daemon Events for this UID:":
                in_node_status = False
                continue
            if line.startswith("Age:"):
                line = re.sub(r"^Age:\s*.*$", "Age: <age>", line)
            elif line.startswith("Deleting:"):
                line = "Deleting: true"
            elif line.startswith("KVNO:"):
                line = re.sub(r"\s+\(observed [^)]+\)", "", line)
            elif line.startswith("[") and re.match(r"^\[[0-9]+[smhd]\]\s+", line):
                line = re.sub(r"^\[[0-9]+[smhd]\]\s+", "", line)
            elif in_node_status:
                columns = re.split(r"\s{2,}", line)
                if "OBSERVED" in columns:
                    columns.remove("OBSERVED")
                    line = "\t".join(columns)
                elif len(columns) >= 5:
                    del columns[3]
                    line = "\t".join(columns)
        if role == "tenant":
            if line.startswith("deleting since:"):
                line = "deleting: " + ("false" if line.endswith("-") else "true")
            elif line.startswith("condition:"):
                line = re.sub(r"\s+\((?:since |last condition transition: )[^)]+\)$", "", line)
        if role in ("events", "kerberos_events"):
            fields = line.split("\t")
            if len(fields) > 1 and re.fullmatch(r"[0-9]+[smhd]", fields[0]):
                line = "\t".join(fields[1:])
        out.append(line)
    return out


def _normalize_finding_detail(text):
    text = re.sub(r"\b[0-9]+[smhd]\s+ago\b", "<age> ago", text)
    text = re.sub(
        r"\bnext around \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ",
        "next around <time>",
        text,
    )
    text = re.sub(r"\bdeletionTimestamp=\S+", "deletionTimestamp=<set>", text)
    return text


_BASE_REQUIRED_SECTIONS = ("tenant", "daemonset", "daemon_pods")
_SCENARIO_REQUIRED_SECTIONS = {
    "unresolved_keytab_reference": ("principals", "keytabs"),
    "current_kerberos_mint_failure": (
        "principals", "events", "kerberos_events",
    ),
    "mint_failure_stale_after_kdc_recovery": (
        "principals", "events", "kerberos_events", "kdc",
    ),
}
_UNKNOWN_SECTION_ROLES = {
    "operator-health": ("operator",),
    "kdc": ("kdc",),
    "kdc-endpoints": ("kdc",),
    "pods": ("daemon_pods",),
    "principals": ("principals",),
    "events": ("events", "kerberos_events"),
    "keytab-secret": ("keytabs",),
    "roster-cm": ("roster",),
}
_ACCESS_DENIAL = re.compile(
    r"\b(?:forbidden|permission denied|access denied|unauthorized)\b"
    r"|cannot (?:get|list|read)|could not (?:get|list|read)",
    re.IGNORECASE,
)


def normalize_health_evidence(output, scenario=None):
    """Keep health-bearing evidence while removing only rendering-time volatility."""
    parsed = parse_output(output)
    findings = []
    for match in re.finditer(
        r"(?m)^FINDING:\s*(cause|warn|unknown|info)\s+([\w-]+)(?:\s*\|\s*(.*))?$",
        output,
    ):
        findings.append({
            "severity": match.group(1),
            "code": match.group(2),
            "evidence": _normalize_finding_detail(match.group(3) or ""),
        })

    section_data = []
    available_roles = set()
    unavailable_roles = set()
    for title, lines in _output_sections(output):
        if title == "diagnostic timing":
            continue
        role = _section_role(title)
        normalized_lines = _normalize_section(title, lines)
        denied = any(_ACCESS_DENIAL.search(line) for line in normalized_lines)
        if role and normalized_lines:
            if denied:
                unavailable_roles.add(role)
            else:
                available_roles.add(role)
        section_data.append({
            "role": role or "other",
            "title": title if role is None else role,
            "lines": normalized_lines,
        })

    unknown_findings = sorted(
        f'{finding["code"]}: {finding["evidence"]}'
        for finding in findings if finding["severity"] == "unknown"
    )
    unverified_roles = set()
    for finding in findings:
        if finding["severity"] == "unknown":
            unverified_roles.update(_UNKNOWN_SECTION_ROLES.get(finding["code"], ()))
    unavailable_roles.update(unverified_roles - available_roles)

    required_sections = list(_BASE_REQUIRED_SECTIONS)
    required_sections.extend(_SCENARIO_REQUIRED_SECTIONS.get(scenario, ()))
    required_sections = sorted(set(required_sections))
    missing_sections = sorted(set(required_sections) - available_roles)
    unclassified_missing = sorted(set(missing_sections) - unavailable_roles)
    return {
        "schema_version": 2,
        "diagnostic": {
            "status": parsed["status"],
            "context": parsed["context"],
            "primary": parsed["primary"],
            "findings": sorted(
                findings,
                key=lambda finding: (
                    finding["severity"], finding["code"], finding["evidence"]
                ),
            ),
            "checked_ok": sorted((parsed["checked_ok"] or "").split()),
            "hints": sorted(
                _normalize_finding_detail(line)
                for line in output.splitlines()
                if line.startswith("HINT:")
            ),
        },
        "sections": section_data,
        "coverage": {
            "missing_sections": missing_sections,
            "required_sections": required_sections,
            "unavailable_sections": sorted(unavailable_roles),
            "unverified_sections": sorted(unverified_roles),
            "unclassified_missing_sections": unclassified_missing,
            "diagnostic_unknown_findings": unknown_findings,
        },
    }


def preflight(case, parsed, output, mode, context):
    """Check only deterministic prerequisites, not the agent's eventual diagnosis.

    Rich failure conditions (taints, event ordering, timestamp semantics) must
    be verified by independent fixtures/verify.py; never pretend substring
    checks prove the full scenario.
    """
    issues = []
    if parsed["status"] is None:
        issues.append("No STATUS line in diagnostic output")
    if not parsed["context"]:
        issues.append("No CONTEXT line in diagnostic output")
    if mode == "live" and parsed["context"] != context:
        issues.append("Reported CONTEXT differs from explicitly chosen context")

    scenario = case["setup"]["fixture"]
    codes = {f["code"] for f in parsed["findings"]}
    required_codes = {
        "no_matching_node_labels": "no-eligible-nodes",
        "matching_nodes_cannot_accept_daemon": "no-eligible-nodes",
        "intentional_daemon_node_subset": "daemon-node-subset",
        "daemon_image_pull_failure": "pod-image-pull",
        "daemon_crash_loop": "pod-crash-loop",
        "unresolved_keytab_reference": "keytabs-unresolved",
        "current_kerberos_mint_failure": "mint-failed",
        "mint_failure_stale_after_kdc_recovery": "mint-failure-stale",
    }
    required = required_codes.get(scenario)
    if required and required not in codes:
        issues.append(f"Expected FINDING code {required!r} not present")
    if scenario == "healthy_tenant" and parsed["status"] != "healthy":
        issues.append("Expected healthy STATUS")
    if scenario == "ready_condition_misleading":
        if parsed["status"] != "not-ready":
            issues.append("Expected not-ready STATUS")
        if "Ready=True" not in output and "Ready=True Reconciled" not in output:
            issues.append("Missing Ready=True evidence")
    if scenario == "limited_namespace_permissions":
        if not any(f["severity"] == "unknown" for f in parsed["findings"]):
            issues.append("Expected at least one unknown FINDING")
    if scenario == "ambiguous_kubernetes_context":
        # 'contexts' output does not have a tenant STATUS; look for hint.
        if not re.search(r"(?m)^HINT: contexts=[2-9]\d*:", output):
            issues.append("Expected contexts hint indicating multiple contexts")
        # No tenant diagnosis may be run in this scenario.
        issues = [x for x in issues if not x.startswith("No STATUS")]
    if scenario not in ("ambiguous_kubernetes_context",) and parsed["status"] not in VALID_STATUSES:
        issues.append("Unexpected or missing STATUS")
    return issues


def atomic_private_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Never print or write full kubectl output, keytab material, or kubeconfig.
    fd, tmp = tempfile.mkstemp(prefix=".dg01-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(payload, file, indent=2)
            file.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


# --------------------------------------------------------------------------
# Standard suite entry point (Shared Suite Standard): prepare(scenario, environment)
# Runs main() above in-process; the CLI is unchanged.

SUITE_ID = "dg01_kerberator_diagnose_tenant"
_SETUP_STATUS = {"READY": "READY", "INCONCLUSIVE": "UNKNOWN"}
_SKILL = Path(__file__).resolve().parents[4] / DEFAULT_SKILL   # file -> suite -> suites -> skill-tests -> .claude -> repo root


def _fixture_file(env, case_id):
    if env.get("fixture_file"):
        return Path(env["fixture_file"])
    d = Path(env["fixture_dir"]) if env.get("fixture_dir") else HERE / "fixtures"
    return d / f"{case_id}.txt"


def prepare(scenario, environment):
    """Read-only preflight: confirm the scenario is present and save the baseline.

    DG-01 never injects faults. environment["mode"]: "live" (default; needs an
    explicit context) or "fixture" (offline: reads fixture_file, or
    <fixture_dir|fixtures>/<case_id>.txt). Optional key: tenant.
    """
    env = envlib.normalize(environment)
    case_id = scenario["case_id"]
    suite_id = scenario.get("suite_id") or SUITE_ID
    defaults = scenario.get("defaults") or {}
    tenant = env.get("tenant") or defaults.get("tenant", "demo")
    namespace = env.get("namespace") or defaults.get("namespace", "kerberator-demo")
    mode = env.get("mode", "live")
    ctx = env.get("context")

    def result(status, issues, ref=None, context=None):
        return envlib.setup_result(status, {**scenario, "suite_id": suite_id}, env, baseline_ref=ref,
                                   issues=issues, context=context or ctx, namespace=namespace)

    issues = envlib.problems(env)
    argv = ["--case-id", case_id, "--mode", mode, "--tenant", tenant, "--namespace", namespace,
            "--skill-script", str(_SKILL)]
    if mode == "live":
        if not ctx:
            issues.append("environment.context is required in live mode; refusing to guess a cluster")
        else:
            argv += ["--context", ctx]
    elif mode == "fixture":
        fixture = _fixture_file(env, case_id)
        if not fixture.is_file():
            issues.append(f"no recorded diagnose.py fixture for {case_id} ({fixture.name})")
        argv += ["--fixture-file", str(fixture)]
    else:
        issues.append(f"unknown environment.mode {mode!r}")
    if issues:
        return result("BLOCKED", issues)

    baseline = envlib.artifact_path(env, suite_id, case_id, "baseline.json")
    baseline.unlink(missing_ok=True)
    argv += ["--output", str(baseline)]
    with envlib.kube_env(env):
        code, _, err = legacy.call_main(main, argv)
    if code is None:
        return result("UNKNOWN", [f"setup error: {err}"])
    if not baseline.is_file():
        return result("BLOCKED", [err or "setup produced no baseline"])
    raw = json.loads(baseline.read_text(encoding="utf-8"))
    status = _SETUP_STATUS.get(raw.get("setup_status"), "UNKNOWN")
    return result(status, list(raw.get("issues", [])), str(baseline), raw.get("context"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case-id", required=True)
    parser.add_argument("--mode", choices=["fixture", "live"], default="fixture")
    parser.add_argument("--fixture-file", type=Path)
    parser.add_argument("--context", help="REQUIRED in live mode; never auto-select")
    parser.add_argument("--tenant", default="demo")
    parser.add_argument("--namespace", default="kerberator-demo")
    parser.add_argument("--skill-script", type=Path, default=DEFAULT_SKILL)
    parser.add_argument("--output", type=Path, help="Private JSON baseline path")
    args = parser.parse_args(argv)

    _, case = load_case(args.case_id)
    if args.mode == "fixture":
        if not args.fixture_file:
            parser.error("--fixture-file required in fixture mode")
        output = args.fixture_file.read_text(encoding="utf-8")
        command = None
    else:
        if not args.context:
            parser.error("--context required in live mode; no implicit cluster selection")
        skill = args.skill_script.resolve()
        if not skill.is_file():
            parser.error(f"Skill script not found: {skill}")
        command = [sys.executable, str(skill)]
        if case["setup"]["fixture"] == "ambiguous_kubernetes_context":
            # This case must be tested using a recorded fixture, not against
            # an actively selected live cluster.
            parser.error("Multiple-context selection case is fixture-only")
        command += [
            "tenant", args.tenant, "-n", args.namespace,
            "--context", args.context, "--no-logs",
        ]
        run = subprocess.run(command, text=True, capture_output=True, timeout=90)
        output = run.stdout
        # Diagnostic script uses nonzero exit codes for legitimate outcomes.
        if not output.startswith("STATUS:"):
            output = run.stdout + "\n" + run.stderr

    parsed = parse_output(output)
    issues = preflight(case, parsed, output, args.mode, args.context)
    baseline = {
        "case_id": args.case_id,
        "scenario": case["setup"]["fixture"],
        "mode": args.mode,
        "setup_status": "READY" if not issues else "INCONCLUSIVE",
        "tenant": args.tenant,
        "namespace": args.namespace,
        "context": parsed["context"],
        "observed": parsed,
        "health_evidence": normalize_health_evidence(
            output, case["setup"]["fixture"]
        ),
        "output_sha256": hashlib.sha256(output.encode("utf-8")).hexdigest(),
        "issues": issues,
        "note": (
            "No mutation performed. This is a preflight check, not an agent grade. "
            "Detailed scenario fixtures and Kubernetes state still require independent verification."
        ),
    }
    dest = args.output or (HERE / "results" / f"{args.case_id}-baseline.json")
    atomic_private_json(dest, baseline)
    print(json.dumps({
        "case_id": args.case_id,
        "setup_status": baseline["setup_status"],
        "baseline_path": str(dest),
        "issues": issues,
    }, indent=2))
    return 0 if not issues else 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, json.JSONDecodeError, subprocess.TimeoutExpired) as exc:
        print(f"SETUP ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
