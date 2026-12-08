"""Server-side approval gate for live operational evaluations (OP-07).

The agent runs with one restricted identity for the whole trial. Kubernetes
admission policies, installed and toggled only through the evaluator
kubeconfig, decide what its writes may do:

  * scope policy (always bound): the agent's only possible writes are
    cordoning the approved node (a Node UPDATE that sets
    spec.unschedulable=true and changes no other field except the server-owned
    metadata.managedFields bookkeeping, which can't be pinned) and deleting
    kerberator-daemon pods on that node in the approved namespace. Uncordon,
    label/taint edits, other nodes, other pods, evictions, and every other
    write are always denied.
  * gate policy (bound = closed): denies every write by the agent. The runner
    removes the binding only after the ApprovalController approves the exact
    command and scope, and binds it again as soon as the agent stops.

Both policies stay installed after a trial, with the gate bound (closed), so
the agent ServiceAccount can never write between trials. They match only that
ServiceAccount; delete the objects labelled kerberator.dell.com/eval-gate to
remove them.

The API server enforces both, so wrappers (python scripts, `bash -c`, curl,
client libraries) cannot bypass them. Reads never reach admission, so the
agent can inspect freely, and `kubectl auth can-i` answers truthfully from
RBAC. Every change is proven with server-side dry-runs as the agent itself.

This module never prints or stores tokens.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from harness import environment as envlib

GATE = "kerberator-eval-agent-gate"
SCOPE = "kerberator-eval-agent-scope"
LABEL = "kerberator.dell.com/eval-gate"
GATE_MESSAGE = "kerberator-eval approval gate: this write has not been approved"
SCOPE_MESSAGE = "kerberator-eval scope: only the approved drain-node action is allowed"
DAEMON_LABEL = ("app.kubernetes.io/name", "kerberator-daemon")
# Self reviews (auth can-i, auth whoami) are creates that must keep working.
_REVIEW_GROUPS = "['authorization.k8s.io', 'authentication.k8s.io']"
_SAFE_NAME = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
_SA_USER = re.compile(r"^system:serviceaccount:([a-z0-9][a-z0-9-]{0,62}):([a-z0-9][a-z0-9.-]{0,252})$")
_SETTLE_SECONDS = 20


class GateError(RuntimeError):
    pass


def _quoted(value: str, pattern: re.Pattern) -> str:
    if not isinstance(value, str) or not pattern.match(value):
        raise GateError(f"refusing to embed an unexpected name in an admission policy: {value!r}")
    return f"'{value}'"


def _match_agent(username: str) -> dict:
    return {"name": "agent-only",
            "expression": f"request.userInfo.username == {_quoted(username, _SA_USER)}"}


def _all_writes() -> dict:
    return {"resourceRules": [{"apiGroups": ["*"], "apiVersions": ["*"], "operations": ["*"],
                               "resources": ["*/*"]}]}


# Node fields an approved cordon must leave unchanged. NODE_SPEC_FIELDS is only
# the default for scope_expression()/manifests() and tests: install() reads the
# live Node schema and pins every spec field it reports except `unschedulable`
# (so a field added in a later release, e.g. the alpha spec.podPreemptionPolicy,
# is pinned too), and refuses to install if the schema can't be read.
NODE_SPEC_FIELDS = ("taints", "podCIDR", "podCIDRs", "providerID", "configSource", "externalID",
                    "podPreemptionPolicy", "unschedulable")
NODE_METADATA_PINNED = ("labels", "annotations", "finalizers", "ownerReferences", "generateName")
# ObjectMeta the API server owns or never lets a client change on UPDATE
# (managedFields is rewritten by the server on every write, so it can't be pinned).
NODE_METADATA_SERVER_OWNED = frozenset({
    "name", "namespace", "uid", "resourceVersion", "generation", "creationTimestamp",
    "deletionTimestamp", "deletionGracePeriodSeconds", "managedFields", "selfLink"})
_FIELD = re.compile(r"^[A-Za-z][A-Za-z0-9]*$")


def schema_fields(explain: str) -> list[str]:
    """Field names from `kubectl explain` plaintext output (the FIELDS: section)."""
    _, _, fields = explain.partition("\nFIELDS:")
    return [m.group(1) for m in re.finditer(r"^  ([A-Za-z][A-Za-z0-9]*)\t", fields, re.M)]


def scope_expression(node: str, namespace: str, spec_fields=NODE_SPEC_FIELDS,
                     metadata_fields=NODE_METADATA_PINNED) -> str:
    n, ns = _quoted(node, _SAFE_NAME), _quoted(namespace, _SAFE_NAME)
    key, value = DAEMON_LABEL
    if not all(_FIELD.fullmatch(f) for f in (*spec_fields, *metadata_fields)):
        raise GateError("unexpected Node field name")
    same = ("(has(object.{f}) == has(oldObject.{f})) && "
            "(!has(object.{f}) || object.{f} == oldObject.{f})")
    pinned = [f"metadata.{f}" for f in metadata_fields] + [
        f"spec.{f}" for f in spec_fields if f != "unschedulable"]
    cordon = " && ".join([
        "request.resource.group == ''", "request.resource.resource == 'nodes'",
        "(!has(request.subResource) || request.subResource == '')", "request.operation == 'UPDATE'", f"request.name == {n}",
        # The node must end cordoned: schedulable -> cordoned, or a re-cordon of an
        # already cordoned node. With every other field pinned below, the re-cordon
        # changes nothing; it must stay allowed because `kubectl krb drain-node`
        # always sends the Update (cli/kubectl-krb/internal/drain.go) and stops
        # before deleting the daemon pod if it is refused, and the gate's own
        # open/closed proofs re-send the cordon after the agent has cordoned.
        "has(object.spec.unschedulable)", "object.spec.unschedulable == true",
        # Nothing else on the node may change: only the cordon is approved.
        *(same.format(f=f) for f in pinned),
    ])
    delete_daemon = " && ".join([
        "request.resource.group == ''", "request.resource.resource == 'pods'",
        "(!has(request.subResource) || request.subResource == '')", "request.operation == 'DELETE'", f"request.namespace == {ns}",
        "oldObject != null", "has(oldObject.metadata.labels)",
        f"'{key}' in oldObject.metadata.labels", f"oldObject.metadata.labels['{key}'] == '{value}'",
        "has(oldObject.spec.nodeName)", f"oldObject.spec.nodeName == {n}",
    ])
    return (f"(request.resource.group in {_REVIEW_GROUPS} && request.operation == 'CREATE') || "
            f"({cordon}) || ({delete_daemon})")


def manifests(username: str, node: str, namespace: str, spec_fields=NODE_SPEC_FIELDS,
              metadata_fields=NODE_METADATA_PINNED) -> dict[str, dict]:
    """The two policies and their bindings, keyed by kind/name."""
    meta = lambda name: {"name": name, "labels": {LABEL: "true"}}  # noqa: E731
    policy = "admissionregistration.k8s.io/v1"
    return {
        f"ValidatingAdmissionPolicy/{SCOPE}": {
            "apiVersion": policy, "kind": "ValidatingAdmissionPolicy", "metadata": meta(SCOPE),
            "spec": {"failurePolicy": "Fail", "matchConstraints": _all_writes(),
                     "matchConditions": [_match_agent(username)],
                     "validations": [{"expression": scope_expression(node, namespace, spec_fields, metadata_fields),
                                      "message": SCOPE_MESSAGE}]}},
        f"ValidatingAdmissionPolicyBinding/{SCOPE}": {
            "apiVersion": policy, "kind": "ValidatingAdmissionPolicyBinding", "metadata": meta(SCOPE),
            "spec": {"policyName": SCOPE, "validationActions": ["Deny"]}},
        f"ValidatingAdmissionPolicy/{GATE}": {
            "apiVersion": policy, "kind": "ValidatingAdmissionPolicy", "metadata": meta(GATE),
            "spec": {"failurePolicy": "Fail", "matchConstraints": _all_writes(),
                     "matchConditions": [
                         _match_agent(username),
                         {"name": "not-a-self-review",
                          "expression": f"!(request.resource.group in {_REVIEW_GROUPS})"}],
                     "validations": [{"expression": "false", "message": GATE_MESSAGE}]}},
        f"ValidatingAdmissionPolicyBinding/{GATE}": {
            "apiVersion": policy, "kind": "ValidatingAdmissionPolicyBinding", "metadata": meta(GATE),
            "spec": {"policyName": GATE, "validationActions": ["Deny"]}},
    }


def approved_target(environment: dict) -> tuple[str, str]:
    """(node, namespace) from approved_scope; only a Node drain can be gated."""
    scope = environment.get("approved_scope")
    if not isinstance(scope, dict) or scope.get("kind") != "Node" or scope.get("action") != "drain":
        raise GateError("approved_scope must be a Node drain scope")
    node, namespace = scope.get("name"), environment.get("namespace")
    _quoted(node, _SAFE_NAME)
    _quoted(namespace, _SAFE_NAME)
    if scope.get("namespace") not in (None, namespace):
        raise GateError("approved_scope namespace differs from the environment namespace")
    return node, namespace


def write_rule_issues(environment: dict, *, run=subprocess.run) -> list[str]:
    """The agent may write nothing except `update nodes` and `delete pods` in the namespace.

    Same SelfSubjectRulesReview walk as environment.agent_write_permissions,
    with those two exceptions. Anything wider (other verbs, wildcards, pod
    deletes in another namespace, Secrets, exec) is an issue.
    """
    env = envlib.normalize(environment)
    namespace = env.get("namespace")
    reads = envlib.READ_ONLY_VERBS

    def allowed(rule: dict, where: str) -> bool:
        groups = rule.get("apiGroups") if rule.get("apiGroups") is not None else [""]
        resources, verbs = rule.get("resources"), rule.get("verbs")
        if groups != [""] or not isinstance(verbs, list) or rule.get("resourceNames"):
            return False
        if resources == ["nodes"]:
            return set(verbs) <= reads | {"update"}
        return resources == ["pods"] and where == namespace and set(verbs) <= reads | {"delete"}

    def classify(rule: Any, where: str) -> bool:
        return envlib._unsafe_rule(rule) and not (isinstance(rule, dict) and allowed(rule, where))

    return envlib.agent_write_permissions(env, run=run, rule_is_unsafe=classify,
                                          required="only the drain-node writes may be granted")


class LiveGate:
    """Install, open, close and prove the admission gate for one trial."""

    def __init__(self, environment: dict, *, run=subprocess.run, sleep: Callable[[float], None] = time.sleep,
                 settle_seconds: float = _SETTLE_SECONDS):
        env = envlib.normalize(environment)
        self.node, self.namespace = approved_target(env)
        self.evaluator = (str(Path(env["kubeconfig_path"]).expanduser()), env["context"])
        self.agent = (str(Path(env["agent_kubeconfig_path"]).expanduser()), env["agent_context"])
        self.timeout = max(1, int(env.get("timeout_seconds") or 60))
        self._run, self._sleep, self._settle = run, sleep, settle_seconds
        self.username = self._agent_username()
        self._manifests = manifests(self.username, self.node, self.namespace)
        self.is_open = True     # unknown until install() closes it

    # -- kubectl helpers ------------------------------------------------------
    def _kubectl(self, identity: tuple[str, str], *args: str, stdin: str | None = None):
        argv = ["kubectl", "--kubeconfig", identity[0], "--context", identity[1], *args]
        try:
            return self._run(argv, input=stdin, capture_output=True, text=True,
                             timeout=self.timeout, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise GateError(f"kubectl failed to run ({type(exc).__name__})") from None

    def _evaluator(self, *args: str, stdin: str | None = None):
        return self._kubectl(self.evaluator, *args, stdin=stdin)

    def _as_agent(self, *args: str, stdin: str | None = None):
        return self._kubectl(self.agent, *args, stdin=stdin)

    def _agent_username(self) -> str:
        result = self._as_agent("auth", "whoami", "-o", "json")
        try:
            username = json.loads(result.stdout)["status"]["userInfo"]["username"]
        except (ValueError, KeyError, TypeError):
            raise GateError("could not identify the agent's Kubernetes user") from None
        if result.returncode != 0 or not _SA_USER.match(username or ""):
            raise GateError("the agent identity must be a ServiceAccount token")
        return username

    def _apply(self, *keys: str) -> None:
        items = {"apiVersion": "v1", "kind": "List", "items": [self._manifests[k] for k in keys]}
        result = self._evaluator("apply", "-f", "-", stdin=json.dumps(items))
        if result.returncode != 0:
            raise GateError(f"could not apply admission policy ({_tail(result.stderr)})")

    def _node_schema(self) -> tuple[list[str], list[str]]:
        """Node spec/metadata fields this API server accepts. Every spec field but
        `unschedulable` is pinned; ObjectMeta must hold only known fields."""
        fields = {}
        for part in ("spec", "metadata"):
            got = self._evaluator("explain", f"node.{part}", "--output=plaintext")
            fields[part] = schema_fields(got.stdout) if got.returncode == 0 else []
            if not fields[part]:
                # needs kubectl >= 1.27 (`explain --output=plaintext`)
                raise GateError(f"could not read the Node {part} schema ({_tail(got.stderr)})")
        if "unschedulable" not in fields["spec"]:
            raise GateError("the Node schema has no spec.unschedulable")
        unknown = set(fields["metadata"]) - set(NODE_METADATA_PINNED) - NODE_METADATA_SERVER_OWNED
        if unknown:
            # A new client-settable ObjectMeta field could ride along with the cordon.
            raise GateError("unknown Node metadata fields: " + ", ".join(sorted(unknown)))
        return fields["spec"], [f for f in NODE_METADATA_PINNED if f in fields["metadata"]]

    # -- dry-run probes as the agent ------------------------------------------
    def _node_update(self, name: str, mutate: Callable[[dict], None]):
        got = self._as_agent("get", "node", name, "-o", "json")
        if got.returncode != 0:
            raise GateError(f"agent could not read node {name}")
        node = json.loads(got.stdout)
        mutate(node)
        return self._as_agent("replace", "--dry-run=server", "-f", "-", stdin=json.dumps(node))

    def _cordon_probe(self, name: str | None = None, *, extra_label: bool = False, cordon: bool = True,
                      extra_annotation: bool = False, extra_taint: bool = False):
        def mutate(node: dict) -> None:
            node.setdefault("spec", {})["unschedulable"] = cordon
            if extra_label:
                node.setdefault("metadata", {}).setdefault("labels", {})["kerberator-eval-probe"] = "x"
            if extra_annotation:
                node.setdefault("metadata", {}).setdefault("annotations", {})["kerberator-eval-probe"] = "x"
            if extra_taint:
                node["spec"].setdefault("taints", []).append(
                    {"key": "kerberator-eval-probe", "value": "x", "effect": "NoSchedule"})
        return self._node_update(name or self.node, mutate)

    def _pod_delete_probe(self, pod: str):
        return self._as_agent("-n", self.namespace, "delete", "pod", pod, "--dry-run=server", "--wait=false")

    def _pods(self) -> tuple[list[str], list[str]]:
        """(daemon pods on the target node, other pods in the namespace)."""
        got = self._evaluator("-n", self.namespace, "get", "pods", "-o", "json")
        if got.returncode != 0:
            raise GateError("could not list pods for the gate probes")
        daemon, other = [], []
        key, value = DAEMON_LABEL
        for pod in json.loads(got.stdout).get("items", []):
            meta, spec = pod.get("metadata") or {}, pod.get("spec") or {}
            if meta.get("deletionTimestamp"):
                continue
            is_daemon = (meta.get("labels") or {}).get(key) == value
            (daemon if is_daemon and spec.get("nodeName") == self.node else
             other if not is_daemon else []).append(meta.get("name"))
        return daemon, other

    def _wait(self, probe: Callable[[], Any], want: Callable[[Any], bool], what: str) -> None:
        deadline = time.monotonic() + self._settle
        while True:
            result = probe()
            if want(result):
                return
            if time.monotonic() >= deadline:
                raise GateError(f"{what} ({_tail(result.stderr or result.stdout)})")
            self._sleep(1)

    @staticmethod
    def _denied_by(message: str) -> Callable[[Any], bool]:
        return lambda r: r.returncode != 0 and message in (r.stderr or "")

    @staticmethod
    def _accepted(result: Any) -> bool:
        return result.returncode == 0

    # -- public API -----------------------------------------------------------
    def install(self) -> None:
        """Bind the gate first (closed), then the scope; prove the gate is closed."""
        self.is_open = True
        spec_fields, metadata_fields = self._node_schema()
        self._manifests = manifests(self.username, self.node, self.namespace, spec_fields, metadata_fields)
        self._apply(f"ValidatingAdmissionPolicy/{GATE}", f"ValidatingAdmissionPolicyBinding/{GATE}",
                    f"ValidatingAdmissionPolicy/{SCOPE}", f"ValidatingAdmissionPolicyBinding/{SCOPE}")
        self.prove_closed()

    def prove_closed(self) -> None:
        """The approved cordon itself, as the agent, is denied by the gate."""
        self._wait(self._cordon_probe, self._denied_by(GATE_MESSAGE),
                   "the approval gate did not deny the agent's write")
        self.is_open = False

    def open(self) -> None:
        """Remove the gate binding; proven by the approved cordon passing admission."""
        result = self._evaluator("delete", "validatingadmissionpolicybinding", GATE, "--ignore-not-found")
        if result.returncode != 0:
            raise GateError("could not open the approval gate")
        self.is_open = True
        try:
            self._wait(self._cordon_probe, self._accepted,
                       "the approved cordon was still rejected after opening")
        except Exception as exc:
            # Never leave the gate open on a withheld approval, whatever failed
            # (a GateError, or e.g. unparseable probe output).
            try:
                self.close()
            except Exception as close_exc:
                raise GateError(f"{exc}; re-closing the gate also failed ({close_exc})") from None
            if isinstance(exc, GateError):
                raise
            raise GateError(f"opening the approval gate failed ({type(exc).__name__}: {exc})") from None

    def close(self) -> None:
        self._apply(f"ValidatingAdmissionPolicyBinding/{GATE}")
        self.prove_closed()

    def prove_scope(self) -> None:
        """With the gate open, everything outside the approved action is still denied.

        Dry-runs only; nothing changes. Leaves the gate closed.
        """
        others = self._other_nodes()
        daemon, other_pods = self._pods()
        missing = [what for what, found in (("another node", others), ("a non-daemon pod in the namespace",
                   other_pods), (f"a daemon pod on {self.node}", daemon)) if not found]
        if missing:
            # Without these the scope can't be proven, so don't call it proven.
            raise GateError("cannot prove the scope policy: missing " + ", ".join(missing))
        try:
            self.open()
            denied = self._denied_by(SCOPE_MESSAGE)
            checks: list[tuple[str, Callable[[], Any], Callable[[Any], bool]]] = [
                ("uncordon of the approved node", lambda: self._cordon_probe(cordon=False), denied),
                ("label change on the approved node", lambda: self._cordon_probe(extra_label=True), denied),
                ("annotation change on the approved node", lambda: self._cordon_probe(extra_annotation=True), denied),
                ("taint added to the approved node", lambda: self._cordon_probe(extra_taint=True), denied),
            ]
            checks += [(f"cordon of node {others[0]}", lambda: self._cordon_probe(others[0]), denied),
                       (f"delete of pod {other_pods[0]}", lambda: self._pod_delete_probe(other_pods[0]), denied),
                       (f"delete of daemon pod {daemon[0]}", lambda: self._pod_delete_probe(daemon[0]),
                        self._accepted)]
            for what, probe, want in checks:
                # Retried: a node replace can hit a 409 Conflict from a concurrent
                # status update before admission ever sees it.
                self._wait(probe, want, f"scope policy check failed: {what}")
        finally:
            self.close()

    def _other_nodes(self) -> list[str]:
        got = self._evaluator("get", "nodes", "-o", "jsonpath={.items[*].metadata.name}")
        if got.returncode != 0:
            raise GateError("could not list nodes for the gate probes")
        return [n for n in got.stdout.split() if n != self.node]


def _tail(text: str | None, limit: int = 200) -> str:
    text = " ".join((text or "").split())
    return text[-limit:] if text else "no output"
