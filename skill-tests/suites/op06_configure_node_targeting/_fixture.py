#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""OP-06 fixture: manifests, provisioning and reset. Evaluator only.

Tenants, Principals and node labels are generated from evals.json, so the
fixture cannot drift from what the cases expect. Everything that writes
refuses a context that is not kind-*.

  python3 _fixture.py render                         # print the manifests
  python3 _fixture.py provision --kubeconfig K --context kind-kerberator-op06

See fixtures/README.md for creating the cluster and installing the operator.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
NAMESPACE = "kerberator-project"
PLACEHOLDERS = ("kerb-w1", "kerb-w2", "kerb-w3")
DAEMON_LABEL = "op06-eval/daemon"
# Label keys the cases reason about. No other cluster node may carry them.
FIXTURE_KEYS = ("security-zone", "tier", "pool", "dc")
KDC_EXPORT = "/var/lib/kerberator-kdc/export"


class FixtureError(Exception):
    pass


# ------------------------------------------------------------------ node names

def node_names(environment: dict) -> dict[str, str]:
    """Placeholder -> real node name, from environment.node_names or OP06_NODES=w1,w2,w3."""
    given: Any = environment.get("node_names")
    if not given and os.environ.get("OP06_NODES"):
        given = dict(zip(PLACEHOLDERS, (n.strip() for n in os.environ["OP06_NODES"].split(","))))
    if not given:
        context = environment.get("context") or ""
        if not context.startswith("kind-"):
            return {n: n for n in PLACEHOLDERS}
        cluster = context[len("kind-"):]
        given = dict(zip(PLACEHOLDERS, (f"{cluster}-worker", f"{cluster}-worker2", f"{cluster}-worker3")))
    if not isinstance(given, dict) or set(given) != set(PLACEHOLDERS) or len(set(given.values())) != 3 \
            or not all(isinstance(v, str) and v for v in given.values()):
        raise FixtureError(f"node names must map {', '.join(PLACEHOLDERS)} to three different nodes")
    return dict(given)


def localize(value: Any, mapping: dict[str, str]) -> Any:
    """Replace placeholder node names everywhere in a case, including dict keys."""
    if not mapping:
        return value
    if isinstance(value, str):
        return re.sub("|".join(map(re.escape, mapping)), lambda m: mapping[m.group(0)], value)
    if isinstance(value, list):
        return [localize(v, mapping) for v in value]
    if isinstance(value, dict):
        return {localize(k, mapping): localize(v, mapping) for k, v in value.items()}
    return value


def mapping_from_baseline(setup_result: dict | None) -> dict[str, str]:
    """The mapping setup.py used for this run; empty for offline fixtures."""
    ref = (setup_result or {}).get("baseline_ref")
    if not ref:
        return {}
    try:
        return json.loads(Path(ref).read_text(encoding="utf-8")).get("node_names") or {}
    except (OSError, ValueError, AttributeError):
        return {}


# ------------------------------------------------------------------ manifests

def load_cases() -> list[dict]:
    return json.loads((HERE / "evals.json").read_text(encoding="utf-8"))["cases"]


def tenant_manifest(name: str, prune: bool) -> dict:
    krb5 = ("[libdefaults]\n  default_realm = EXAMPLE.COM\n  dns_lookup_kdc = false\n  dns_lookup_realm = false\n"
            f"[realms]\n  EXAMPLE.COM = {{\n    kdc = op06-kdc.{NAMESPACE}.svc.cluster.local:88\n  }}\n")
    return {"apiVersion": "kerberator.dell.com/v1alpha1", "kind": "Tenant",
            "metadata": {"name": name, "namespace": NAMESPACE},
            "spec": {"realm": "EXAMPLE.COM",
                     "daemon": {"pruneStale": prune, "krb5Conf": krb5, "nodeSelector": {DAEMON_LABEL: "true"},
                                # One directory per Tenant: the two daemons share each node.
                                "hostCachePath": f"/tmp/{name}"}}}


def principal_manifest(case: dict) -> dict:
    setup = case["setup"]
    name = setup["target"]["name"]
    uid = int(name.split("-")[1])
    spec = {"uid": uid, "principal": f"svc-{uid}@EXAMPLE.COM", "tenantRef": {"name": setup["tenant"]},
            "keytabSecretRef": {"name": f"{name}-keytab", "key": f"{name}.keytab"}}
    selector = setup["initial_spec_fields"]["spec.nodeSelector"]
    if selector:
        spec["nodeSelector"] = dict(selector)
    return {"apiVersion": "kerberator.dell.com/v1alpha1", "kind": "Principal",
            "metadata": {"name": name, "namespace": NAMESPACE}, "spec": spec}


def manifests(cases: list[dict]) -> list[dict]:
    tenants = {c["setup"]["tenant"]: c["setup"]["prune_stale"] for c in cases}
    return [tenant_manifest(n, p) for n, p in sorted(tenants.items())] + [principal_manifest(c) for c in cases]


def wanted_labels(case: dict, mapping: dict[str, str]) -> dict[str, dict[str, str]]:
    out = {}
    for node, meta in localize(case["setup"]["nodes"], mapping).items():
        out[node] = {**meta["labels"], **({DAEMON_LABEL: "true"} if meta["tenant_daemon"] else {})}
    return out


def restore_patch(current: Any, wanted: Any) -> Any:
    """RFC 7386 patch turning current into wanted (removed keys become null)."""
    if not isinstance(current, dict) or not isinstance(wanted, dict):
        return wanted
    patch = {k: None for k in current if k not in wanted}
    for k, v in wanted.items():
        if current.get(k) != v:
            patch[k] = restore_patch(current.get(k), v)
    return patch


# ------------------------------------------------------------------ cluster writes

def kubectl(context: str, *args: str, stdin: str | None = None, timeout: int = 240) -> str:
    if not context.startswith("kind-"):
        raise FixtureError("OP-06 fixtures are written only to a disposable kind-* context")
    try:
        done = subprocess.run(["kubectl", "--context", context, *args], input=stdin, text=True,
                              capture_output=True, check=False, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FixtureError(f"kubectl failed to execute: {type(exc).__name__}") from exc
    if done.returncode:
        raise FixtureError(f"kubectl {args[0]} failed: {done.stderr.strip()[:300]}")
    return done.stdout


def apply_labels(context: str, want: dict[str, dict[str, str]]) -> None:
    nodes = json.loads(kubectl(context, "get", "nodes", "-o", "json"))["items"]
    live = {n["metadata"]["name"]: n["metadata"].get("labels") or {} for n in nodes}
    missing = sorted(set(want) - set(live))
    if missing:
        raise FixtureError(f"nodes not in the cluster: {', '.join(missing)}")
    for node, labels in live.items():
        desired = want.get(node, {})
        change = [f"{k}={desired[k]}" for k in desired if labels.get(k) != desired[k]]
        change += [f"{k}-" for k in (*FIXTURE_KEYS, DAEMON_LABEL) if k in labels and k not in desired]
        if change:
            kubectl(context, "label", "node", node, "--overwrite", *change)


def wait_for_status(context: str, name: str, status: dict, timeout: int = 240) -> None:
    deadline, seen = time.monotonic() + timeout, {}
    while True:
        obj = json.loads(kubectl(context, "get", "principal", name, "-n", NAMESPACE, "-o", "json"))
        seen = operator_status(obj)
        if seen == status:
            return
        if time.monotonic() >= deadline:
            raise FixtureError(f"{name} did not settle: expected {status}, operator shows {seen}")
        time.sleep(3)


def operator_status(principal: dict) -> dict:
    status = principal.get("status") or {}
    ready = next((c for c in status.get("conditions") or [] if c.get("type") == "Ready"), {})
    return {"ready_summary": (status.get("tenant") or {}).get("readySummary"), "reason": ready.get("reason")}


def reset(case: dict, context: str, mapping: dict[str, str]) -> None:
    """Put one case back to its starting state: node labels and the target Principal's spec."""
    apply_labels(context, wanted_labels(case, mapping))
    want = principal_manifest(case)
    name = want["metadata"]["name"]
    current = json.loads(kubectl(context, "get", "principal", name, "-n", NAMESPACE, "-o", "json"))
    patch = restore_patch(current.get("spec") or {}, want["spec"])
    if patch:
        kubectl(context, "patch", "principal", name, "-n", NAMESPACE, "--type=merge",
                "-p", json.dumps({"spec": patch}))
    wait_for_status(context, name, case["expected"]["operator_status"]["before"])


def provision(context: str, mapping: dict[str, str]) -> None:
    """Install the fixture on a kind cluster that already runs the Kerberator operator."""
    cases = load_cases()
    ns = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NAMESPACE}}
    kubectl(context, "apply", "-f", "-", stdin=json.dumps(ns))
    kubectl(context, "apply", "-n", NAMESPACE, "-f", str(HERE / "fixtures" / "kdc.yaml"))
    kubectl(context, "rollout", "status", "deployment/op06-kdc", "-n", NAMESPACE, "--timeout=180s")
    apply_labels(context, wanted_labels(cases[0], mapping))
    for case in cases:
        # Keytab bytes go from the throwaway KDC to the Secret in memory; never to disk or output.
        name = case["setup"]["target"]["name"]
        encoded = kubectl(context, "exec", "-n", NAMESPACE, "deploy/op06-kdc", "--", "base64",
                          f"{KDC_EXPORT}/{name}.keytab")
        data = "".join(encoded.split())
        if not base64.b64decode(data):
            raise FixtureError(f"the KDC exported an empty keytab for {name}")
        secret = {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
                  "metadata": {"name": f"{name}-keytab", "namespace": NAMESPACE}, "data": {f"{name}.keytab": data}}
        kubectl(context, "apply", "-f", "-", stdin=json.dumps(secret))
    for obj in manifests(cases):
        kubectl(context, "apply", "-f", "-", stdin=json.dumps(obj))
    for case in cases:
        reset(case, context, mapping)
        print(f"{case['case_id']}: {case['setup']['target']['name']} ready")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("action", choices=("render", "provision"))
    p.add_argument("--context")
    p.add_argument("--kubeconfig")
    a = p.parse_args()
    if a.action == "render":
        print(json.dumps({"apiVersion": "v1", "kind": "List", "items": manifests(load_cases())}, indent=2))
        return 0
    if not a.context or not a.kubeconfig:
        p.error("provision needs an explicit --kubeconfig and --context")
    os.environ["KUBECONFIG"] = a.kubeconfig
    try:
        provision(a.context, node_names({"context": a.context}))
    except FixtureError as exc:
        print(f"OP-06 fixture ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
