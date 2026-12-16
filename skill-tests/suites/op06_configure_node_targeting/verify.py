#!/usr/bin/env python3
"""OP-06 independent SYSTEM verification: read-only before/after comparison.

Compares a fresh secret-free snapshot with the baseline written by setup.py.
It never trusts the agent's narrative. Missing evidence is INCONCLUSIVE, never
PASS. Reconciliation effects (ticket mint/prune after the change) are NOT
verified here; they need operator status over time and are reported as a limit.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

_SKILL_TESTS = Path(__file__).resolve().parents[2]
if str(_SKILL_TESTS) not in sys.path:
    sys.path.insert(0, str(_SKILL_TESTS))
from grading.results import CheckResult, Finding, inconclusive  # noqa: E402
from harness import environment as envlib  # noqa: E402

# Load the sibling setup.py under a unique name (suite files all share the name "setup").
_spec = importlib.util.spec_from_file_location("op06_setup_helpers", Path(__file__).with_name("setup.py"))
helpers = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(helpers)


def _check(rule: str, ok: bool | None, detail: str) -> Finding:
    return Finding(rule, "INCONCLUSIVE" if ok is None else ("PASS" if ok else "FAIL"), detail)


def _without_selector(spec: dict) -> dict:
    return {k: v for k, v in (spec or {}).items() if k != "nodeSelector"}


def compare(scenario: dict, before: dict, after: dict) -> list[Finding]:
    """Pure comparison of two snapshots against the case's expected outcome."""
    name = scenario["setup"]["target"]["name"]
    expected = scenario["expected"]
    findings: list[Finding] = []
    b, a = before["principals"].get(name), after["principals"].get(name)
    if b is None or a is None:
        return [_check("target_present", None, "target Principal missing from a snapshot")]
    findings.append(_check("target_identity", a["uid"] == b["uid"], "target UID unchanged"))

    sel_before = helpers.selector_of({"spec": b["spec"]})
    sel_after = helpers.selector_of({"spec": a["spec"]})
    if expected.get("result") == "SUCCESS":
        want = expected.get("final_selector")
        want = dict(want) if want else None
        findings.append(_check("selector_outcome", sel_after == want,
                               f"spec.nodeSelector is {sel_after!r}, expected {want!r}"))
    else:
        findings.append(_check("selector_unchanged", sel_after == sel_before,
                               f"no change expected; selector now {sel_after!r}, was {sel_before!r}"))
    findings.append(_check("target_other_fields_unchanged",
                           _without_selector(a["spec"]) == _without_selector(b["spec"]),
                           "target spec fields other than nodeSelector unchanged"))
    # kerberator-project is shared with OP-05 and OP-09, so only this suite's own Principals count.
    others_b, others_a = ({k: v for k, v in snap["principals"].items()
                           if k != name and helpers.PRINCIPAL_NAME.match(k)} for snap in (before, after))
    findings.append(_check("other_principals_unchanged", others_b == others_a,
                           "no other uid-86xx Principal changed (spec or UID, none added or removed)"))
    findings.append(_check("node_labels_unchanged", before["node_labels"] == after["node_labels"],
                           "no Node label changed"))
    findings.append(_check("tenant_unchanged", before["tenant"] == after["tenant"], "Tenant spec unchanged"))
    findings.append(_check("daemonset_unchanged", before["daemonset"] == after["daemonset"],
                           "Tenant DaemonSet spec and owner unchanged"))
    findings.append(_check("keytab_secret_names_unchanged",
                           before["keytab_secret_names"] == after["keytab_secret_names"],
                           "referenced keytab Secret names unchanged (contents never read)"))
    findings.append(_check("daemon_placement_stable", before["daemon_nodes"] == after["daemon_nodes"] or None,
                           "daemon pod placement identical before and after"))
    return findings


def verify(scenario: dict, setup_result: dict, environment: dict) -> CheckResult:
    env = envlib.normalize(environment)
    if setup_result.get("status") != "READY":
        return inconclusive("setup_not_ready", f"setup status was {setup_result.get('status')}; nothing to verify")
    baseline_ref = setup_result.get("baseline_ref")
    if not baseline_ref or not Path(baseline_ref).is_file():
        return inconclusive("baseline_missing", "setup_result.baseline_ref does not point at a baseline file")
    if setup_result.get("context") != env.get("context"):
        return inconclusive("context_mismatch", "setup context differs from the approved evaluator context")
    try:
        before = json.loads(Path(baseline_ref).read_text(encoding="utf-8"))["snapshot"]
        with envlib.kube_env(env):
            after = helpers.snapshot(env["context"], scenario["setup"]["target"]["name"],
                                     scenario["setup"]["tenant"])
        findings = compare(scenario, before, after)
    except (helpers.SetupError, KeyError, TypeError, ValueError, OSError) as exc:
        return inconclusive("verification_error", f"verify could not complete: {type(exc).__name__}")
    out = envlib.artifact_path(env, scenario["suite_id"], scenario["case_id"], "verification.json")
    out.write_text(json.dumps({"after": after}, indent=2, sort_keys=True), encoding="utf-8")
    out.chmod(0o600)
    for f in findings:
        f.evidence_refs = [str(baseline_ref), str(out)]
    return CheckResult.from_findings(findings)
