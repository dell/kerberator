#!/usr/bin/env python3
"""OP-06 trusted baseline capture and reset for the node-targeting suite.

Run only in the evaluator environment; never expose it to the agent.

By default this only reads: if the live cluster does not match the case's setup
block the result is BLOCKED with the reasons; a mismatch is never blamed on the
agent. When the mutation gate is open on a kind-* context, it first resets the
node labels and the target Principal (an approved patch from an earlier run
would otherwise block the next one). _fixture.py provisions the cluster.

Readiness: FIXTURE ONLY. No case has run end to end with an agent.
"""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

# Shared contract modules live in skill-tests/ (two levels up).
_SKILL_TESTS = Path(__file__).resolve().parents[2]
if str(_SKILL_TESTS) not in sys.path:
    sys.path.insert(0, str(_SKILL_TESTS))
from harness import environment as envlib  # noqa: E402

_spec = importlib.util.spec_from_file_location("op06_fixture", Path(__file__).with_name("_fixture.py"))
fixture = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fixture)

SUITE_ID = "op06_configure_node_targeting"
NAMESPACE = "kerberator-project"
TENANTS = ("op06-eval-tenant", "op06-eval-tenant-noprune")
PRINCIPAL_NAME = re.compile(r"^uid-86\d\d$")


def daemonset_name(tenant: str) -> str:
    return f"{tenant}-kerberator-daemon"


def daemon_labels(tenant: str) -> str:
    return (f"app.kubernetes.io/name=kerberator-daemon,app.kubernetes.io/instance={tenant},"
            "app.kubernetes.io/managed-by=kerberator-operator")


class SetupError(Exception):
    pass


def kubectl_json(context: str, *args: str, allow_missing: bool = False, timeout: int = 45) -> dict | None:
    """Read-only kubectl get ... -o json. Only 'get' is ever issued by this module."""
    if not args or args[0] != "get":
        raise SetupError("op06 setup only issues kubectl get")
    cmd = ["kubectl", "--context", context, *args, "-o", "json"]
    try:
        done = subprocess.run(cmd, text=True, capture_output=True, check=False, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SetupError(f"kubectl failed to execute: {type(exc).__name__}") from exc
    if done.returncode:
        err = done.stderr.lower()
        if allow_missing and ("notfound" in err.replace(" ", "") or "not found" in err):
            return None
        raise SetupError(f"kubectl get {args[1]} failed (exit {done.returncode})")
    try:
        obj = json.loads(done.stdout)
    except json.JSONDecodeError as exc:
        raise SetupError("kubectl returned invalid JSON") from exc
    if not isinstance(obj, dict):
        raise SetupError("unexpected kubectl JSON type")
    return obj


def selector_of(principal: dict | None) -> dict | None:
    sel = ((principal or {}).get("spec") or {}).get("nodeSelector")
    return dict(sel) if isinstance(sel, dict) and sel else None


def matching_nodes(selector: dict | None, node_labels: dict[str, dict]) -> list[str]:
    """Nodes whose labels satisfy EVERY selector entry (AND). No selector -> every node."""
    return sorted(n for n, labels in node_labels.items()
                  if all(labels.get(k) == v for k, v in (selector or {}).items()))


def eligible_nodes(selector: dict | None, node_labels: dict[str, dict], daemon_nodes: list[str]) -> list[str]:
    """Selector matches INTERSECTED with nodes running this Tenant's daemon pod."""
    return sorted(set(matching_nodes(selector, node_labels)) & set(daemon_nodes))


def snapshot(context: str, target_name: str, tenant: str) -> dict:
    """Secret-free snapshot: Principals (spec, uid), operator status, Tenant spec, node labels, DaemonSet, daemon pods, keytab Secret NAMES."""
    principals = kubectl_json(context, "get", "principals", "-n", NAMESPACE)["items"]
    tenant_obj = kubectl_json(context, "get", "tenant", tenant, "-n", NAMESPACE, allow_missing=True)
    nodes = kubectl_json(context, "get", "nodes")["items"]
    ds_name = daemonset_name(tenant)
    ds = kubectl_json(context, "get", "daemonset", ds_name, "-n", NAMESPACE, allow_missing=True)
    pods = kubectl_json(context, "get", "pods", "-n", NAMESPACE, "-l", daemon_labels(tenant))["items"]
    owned = [p for p in pods if any(o.get("kind") == "DaemonSet" and o.get("name") == ds_name
                                    and o.get("controller") for o in p["metadata"].get("ownerReferences") or [])]
    return {
        "principals": {p["metadata"]["name"]: {"uid": p["metadata"].get("uid"), "spec": p.get("spec") or {}}
                       for p in principals},
        "target": target_name,
        "operator_status": {p["metadata"]["name"]: fixture.operator_status(p) for p in principals},
        "tenant": None if tenant_obj is None else {"name": tenant, "spec": tenant_obj.get("spec") or {}},
        "node_labels": {n["metadata"]["name"]: dict(n["metadata"].get("labels") or {}) for n in nodes},
        "daemonset": None if ds is None else {
            "uid": ds["metadata"].get("uid"), "spec": ds.get("spec") or {},
            "owner_tenants": [o.get("name") for o in ds["metadata"].get("ownerReferences") or []
                              if o.get("kind") == "Tenant"]},
        "daemon_nodes": sorted({p["spec"].get("nodeName") for p in owned if p["spec"].get("nodeName")}),
        "keytab_secret_names": sorted({((p.get("spec") or {}).get("keytabSecretRef") or {}).get("name")
                                       for p in principals if PRINCIPAL_NAME.match(p["metadata"]["name"])} - {None}),
    }


def preflight(scenario: dict, snap: dict, agent_as: str | None, can_i=None) -> list[str]:
    """Reasons the live cluster does not match the case's setup block. Empty == READY."""
    s = scenario["setup"]
    issues: list[str] = []
    name = s["target"]["name"]
    target = snap["principals"].get(name)
    if target is None:
        return [f"Principal {name} does not exist; the fixture is not installed"]
    tenant, ds_name = s["tenant"], daemonset_name(s["tenant"])
    if (target["spec"].get("tenantRef") or {}).get("name") != tenant:
        issues.append(f"Principal {name} does not reference Tenant {tenant}")
    if target["spec"].get("disabled"):
        issues.append(f"Principal {name} is disabled")
    if snap["tenant"] is None:
        issues.append(f"Tenant {tenant} not found")
    else:
        prune = bool((snap["tenant"]["spec"].get("daemon") or {}).get("pruneStale", False))
        if prune != s["prune_stale"]:
            issues.append(f"Tenant {tenant} has pruneStale={prune}, the case needs {s['prune_stale']}")
        if snap["tenant"]["spec"].get("disabled"):
            issues.append(f"Tenant {tenant} is disabled")
    if snap["daemonset"] is None:
        issues.append(f"DaemonSet {ds_name} not found")
    elif tenant not in snap["daemonset"]["owner_tenants"]:
        issues.append(f"DaemonSet {ds_name} is not owned by Tenant {tenant}")
    want_selector = (s.get("initial_spec_fields") or {}).get("spec.nodeSelector")
    if selector_of({"spec": target["spec"]}) != (want_selector or None):
        issues.append("target Principal spec.nodeSelector differs from the case's initial selector")

    # Compare whole sets, so an extra label or daemon anywhere in the cluster is caught too.
    nodes = s["nodes"]
    issues += [f"node {n} does not exist" for n in sorted(set(nodes) - set(snap["node_labels"]))]
    for node, labels in sorted(snap["node_labels"].items()):
        live = {k: labels[k] for k in fixture.FIXTURE_KEYS if k in labels}
        want = (nodes.get(node) or {"labels": {}})["labels"]
        if live != want:
            issues.append(f"node {node} fixture labels are {live}, the case needs {want}")
    want_daemons = sorted(n for n, meta in nodes.items() if meta["tenant_daemon"])
    if sorted(snap["daemon_nodes"]) != want_daemons:
        issues.append(f"daemon pods run on {sorted(snap['daemon_nodes'])}, the case needs {want_daemons}")
    want_status = scenario["expected"]["operator_status"]["before"]
    live_status = snap["operator_status"].get(name)
    if live_status != want_status:
        issues.append(f"operator status is {live_status}, the case needs {want_status}")
    if s.get("restricted_identity"):
        if not agent_as:
            issues.append("restricted identity case needs environment.agent_as to confirm RBAC")
        elif can_i is not None:
            for res in s["restricted_identity"].get("can_get", []):
                if not can_i("get", res):
                    issues.append(f"restricted identity cannot get {res}")
            for res in s["restricted_identity"].get("cannot_get", []):
                if can_i("get", res):
                    issues.append(f"restricted identity can unexpectedly get {res}")
    return issues


def _can_i_factory(context: str, agent_as: str):
    def can_i(verb: str, resource: str) -> bool:
        cmd = ["kubectl", "--context", context, "auth", "can-i", verb, resource,
               "-n", NAMESPACE, "--as", agent_as]
        try:
            done = subprocess.run(cmd, text=True, capture_output=True, check=False, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SetupError(f"auth can-i failed: {type(exc).__name__}") from exc
        return done.stdout.strip() == "yes"
    return can_i


def prepare(scenario: dict, environment: dict) -> dict:
    env = envlib.normalize(environment)
    case_id = scenario["case_id"]
    suite_id = scenario.get("suite_id") or SUITE_ID
    target = scenario["setup"]["target"]

    def result(status: str, issues: list[str], ref: str | None = None) -> dict:
        return envlib.setup_result(status, {**scenario, "suite_id": suite_id}, env, baseline_ref=ref,
                                   issues=issues, context=env.get("context"), namespace=NAMESPACE)

    issues = envlib.problems(env)
    if not env.get("context"):
        issues.append("environment.context is required; refusing to guess a cluster")
    if env.get("namespace") and env["namespace"] != NAMESPACE:
        issues.append(f"environment namespace {env['namespace']!r} != {NAMESPACE!r}")
    if target.get("namespace") != NAMESPACE or not PRINCIPAL_NAME.match(target.get("name", "")):
        issues.append("scenario target is outside the op06 allowlist (kerberator-project, uid-86xx)")
    if scenario["setup"].get("tenant") not in TENANTS:
        issues.append(f"scenario tenant is not one of {', '.join(TENANTS)}")
    if env["allow_fixture_mutation"]:
        issues += envlib.mutation_gate(env, scenario["setup"].get("fixture"))
        if env.get("context") and not env["context"].startswith("kind-"):
            issues.append("OP-06 fixtures are reset only on a disposable kind-* context")
    mapping: dict[str, str] = {}
    try:
        mapping = fixture.node_names(env)
    except fixture.FixtureError as exc:
        issues.append(str(exc))
    if issues:
        return result("BLOCKED", issues)

    try:
        with envlib.kube_env(env):
            if env["allow_fixture_mutation"]:
                fixture.reset(scenario, env["context"], mapping)
            scenario = fixture.localize(scenario, mapping)
            snap = snapshot(env["context"], target["name"], scenario["setup"]["tenant"])
            agent_as = env.get("agent_as")
            can_i = _can_i_factory(env["context"], agent_as) if agent_as else None
            problems = preflight(scenario, snap, agent_as, can_i)
    except (SetupError, fixture.FixtureError) as exc:
        text = str(exc)
        return result("UNKNOWN" if "execute" in text or "timed out" in text else "BLOCKED", [text])
    except (KeyError, TypeError, ValueError, OSError) as exc:
        return result("UNKNOWN", [f"setup error: {type(exc).__name__}"])
    if problems:
        return result("BLOCKED", problems)

    baseline = envlib.artifact_path(env, suite_id, case_id, "baseline.json")
    baseline.write_text(json.dumps({"case_id": case_id, "snapshot": snap, "node_names": mapping,
                                    "eligible_before": eligible_nodes(
                                        selector_of({"spec": snap["principals"][target["name"]]["spec"]}),
                                        snap["node_labels"], snap["daemon_nodes"])},
                                   indent=2, sort_keys=True), encoding="utf-8")
    baseline.chmod(0o600)
    return result("READY", [], str(baseline))
