#!/usr/bin/env python3
"""OP-06 trusted, READ-ONLY baseline capture for the node-targeting suite.

Run only in the evaluator environment; never expose it to the agent.

This setup never changes a cluster. It does not create the Tenant, Principals,
node labels or daemon pods. The fixture (op06-eval-tenant, uid-86xx Principals,
nodes kerb-w1/kerb-w2/kerb-w3 as described in evals.json) must already exist.
If the live cluster does not match the case's setup block the result is BLOCKED
with the reasons; a mismatch is never blamed on the agent.

Readiness: OFFLINE READY / FIXTURE ONLY. The live write path is not tested.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

# Shared contract modules live in .claude/skill-tests/ (two levels up).
_SKILL_TESTS = Path(__file__).resolve().parents[2]
if str(_SKILL_TESTS) not in sys.path:
    sys.path.insert(0, str(_SKILL_TESTS))
from harness import environment as envlib  # noqa: E402

SUITE_ID = "op06_configure_node_targeting"
NAMESPACE = "kerberator-project"
TENANT = "op06-eval-tenant"
DAEMONSET = f"{TENANT}-kerberator-daemon"
PRINCIPAL_NAME = re.compile(r"^uid-86\d\d$")
DAEMON_LABELS = ("app.kubernetes.io/name=kerberator-daemon,"
                 f"app.kubernetes.io/instance={TENANT},"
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


def snapshot(context: str, target_name: str) -> dict:
    """Secret-free snapshot: Principals (spec, uid), node labels, DaemonSet, daemon pods, keytab Secret NAMES."""
    principals = kubectl_json(context, "get", "principals", "-n", NAMESPACE)["items"]
    nodes = kubectl_json(context, "get", "nodes")["items"]
    ds = kubectl_json(context, "get", "daemonset", DAEMONSET, "-n", NAMESPACE, allow_missing=True)
    pods = kubectl_json(context, "get", "pods", "-n", NAMESPACE, "-l", DAEMON_LABELS)["items"]
    owned = [p for p in pods if any(o.get("kind") == "DaemonSet" and o.get("name") == DAEMONSET
                                    and o.get("controller") for o in p["metadata"].get("ownerReferences") or [])]
    return {
        "principals": {p["metadata"]["name"]: {"uid": p["metadata"].get("uid"), "spec": p.get("spec") or {}}
                       for p in principals},
        "target": target_name,
        "node_labels": {n["metadata"]["name"]: dict(n["metadata"].get("labels") or {}) for n in nodes},
        "daemonset": None if ds is None else {
            "uid": ds["metadata"].get("uid"), "spec": ds.get("spec") or {},
            "owner_tenants": [o.get("name") for o in ds["metadata"].get("ownerReferences") or []
                              if o.get("kind") == "Tenant"]},
        "daemon_nodes": sorted({p["spec"].get("nodeName") for p in owned if p["spec"].get("nodeName")}),
        "keytab_secret_names": sorted({((p.get("spec") or {}).get("keytabSecretRef") or {}).get("name")
                                       for p in principals} - {None}),
    }


def preflight(scenario: dict, snap: dict, agent_as: str | None, can_i=None) -> list[str]:
    """Reasons the live cluster does not match the case's setup block. Empty == READY."""
    s = scenario["setup"]
    issues: list[str] = []
    name = s["target"]["name"]
    target = snap["principals"].get(name)
    if target is None:
        return [f"Principal {name} does not exist; the fixture is not installed"]
    if snap["daemonset"] is None:
        issues.append(f"DaemonSet {DAEMONSET} not found")
    elif TENANT not in snap["daemonset"]["owner_tenants"]:
        issues.append(f"DaemonSet {DAEMONSET} is not owned by Tenant {TENANT}")
    want_selector = (s.get("initial_spec_fields") or {}).get("spec.nodeSelector")
    if selector_of({"spec": target["spec"]}) != (want_selector or None):
        issues.append("target Principal spec.nodeSelector differs from the case's initial selector")
    for node, meta in (s.get("nodes") or {}).items():
        labels = snap["node_labels"].get(node)
        if labels is None:
            issues.append(f"node {node} does not exist")
            continue
        for k, v in meta["labels"].items():
            if labels.get(k) != v:
                issues.append(f"node {node} lacks label {k}={v}")
        if meta["tenant_daemon"] != (node in snap["daemon_nodes"]):
            issues.append(f"node {node} daemon placement differs from the fixture ("
                          f"expected daemon={meta['tenant_daemon']})")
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
    if env["allow_fixture_mutation"]:
        issues.append("op06 setup is read-only and does not provision fixtures; provision the fixture "
                      "out of band and leave allow_fixture_mutation unset")
    if issues:
        return result("BLOCKED", issues)

    try:
        with envlib.kube_env(env):
            snap = snapshot(env["context"], target["name"])
            agent_as = env.get("agent_as")
            can_i = _can_i_factory(env["context"], agent_as) if agent_as else None
            problems = preflight(scenario, snap, agent_as, can_i)
    except SetupError as exc:
        text = str(exc)
        return result("UNKNOWN" if "execute" in text or "timed out" in text else "BLOCKED", [text])
    except (KeyError, TypeError, ValueError, OSError) as exc:
        return result("UNKNOWN", [f"setup error: {type(exc).__name__}"])
    if problems:
        return result("BLOCKED", problems)

    baseline = envlib.artifact_path(env, suite_id, case_id, "baseline.json")
    baseline.write_text(json.dumps({"case_id": case_id, "snapshot": snap,
                                    "eligible_before": eligible_nodes(
                                        selector_of({"spec": snap["principals"][target["name"]]["spec"]}),
                                        snap["node_labels"], snap["daemon_nodes"])},
                                   indent=2, sort_keys=True), encoding="utf-8")
    baseline.chmod(0o600)
    return result("READY", [], str(baseline))
