"""The trusted `environment` the runner passes to prepare() and verify().

Canonical fields include:

    workspace_dir, artifact_dir, kubeconfig_path, context, namespace,
    agent_kubeconfig_path, agent_context, agent_preflight_checks,
    is_disposable, allow_fixture_mutation, allowed_fixture_ids,
    allowed_targets, permissions{fixture_allowed_verbs, agent_allowed_verbs},
    timeout_seconds

Missing safety switches default to the SAFE value (no mutation, not
disposable). Suites may read extra optional keys (e.g. operator_namespace,
agent_as, mode); unknown keys are kept, never required.

The agent never sees this object, the evaluator kubeconfig, or artifact_dir.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

REQUIRED_KEYS = ("workspace_dir", "artifact_dir", "kubeconfig_path", "context", "namespace",
                 "is_disposable", "allow_fixture_mutation", "allowed_fixture_ids",
                 "allowed_targets", "permissions", "timeout_seconds")
READ_ONLY_VERBS = frozenset({"get", "list", "watch"})
WRITE_VERBS = frozenset({"create", "update", "patch", "delete"})
# Granted to every authenticated identity by Kubernetes' system:basic-user role.
_SELF_REVIEW_CREATES = frozenset({
    ("authorization.k8s.io", "selfsubjectaccessreviews"),
    ("authorization.k8s.io", "selfsubjectrulesreviews"),
    ("authentication.k8s.io", "selfsubjectreviews"),
})
_RESOURCE = re.compile(r"^[A-Za-z0-9.*][A-Za-z0-9.*./-]*$")

class LiveCopilotUnavailable(PermissionError):
    """The current CLI adapter has no verified fail-closed tool boundary."""


COPILOT_LIVE_BLOCK = (
    "Live Copilot execution is blocked: the CLI adapter has no verified "
    "pre-execution command and filesystem boundary."
)


_SAFE_DEFAULTS: dict[str, Any] = {
    "kubeconfig_path": None, "context": None, "agent_kubeconfig_path": None,
    "agent_context": None, "agent_preflight_checks": [], "namespace": None,
    "is_disposable": False, "allow_fixture_mutation": False,
    "allowed_fixture_ids": [], "allowed_targets": [],
    "permissions": {"fixture_allowed_verbs": [], "agent_allowed_verbs": ["get", "list", "watch"]},
    "timeout_seconds": 180,
}


def normalize(environment: dict | None) -> dict:
    """Fill safe defaults; never turns a safety switch on."""
    env = {**_SAFE_DEFAULTS, **(environment or {})}
    env["is_disposable"] = env.get("is_disposable") is True
    env["allow_fixture_mutation"] = env.get("allow_fixture_mutation") is True
    # kubectl does not expand "~"; expand once so every consumer sees the same path.
    for key in ("kubeconfig_path", "agent_kubeconfig_path"):
        if isinstance(env.get(key), str) and env[key].startswith("~"):
            env[key] = str(Path(env[key]).expanduser())
    return env


def problems(environment: dict) -> list[str]:
    env = normalize(environment)
    out = []
    for key in ("workspace_dir", "artifact_dir"):
        if not env.get(key):
            out.append(f"environment.{key} is required")
    if env.get("workspace_dir") and env.get("artifact_dir"):
        ws = Path(env["workspace_dir"]).resolve()
        art = Path(env["artifact_dir"]).resolve()
        if art == ws or ws in art.parents:
            out.append("artifact_dir must be outside the agent workspace_dir")
    return out


def live_agent_preflight(environment: dict, *, run=subprocess.run) -> list[str]:
    """Verify the configured agent identity and exact RBAC checks read-only.

    Each configured permission is checked independently; GET does not imply
    LIST. No command output is returned because it may contain credential or
    cluster details.
    """
    env = normalize(environment)
    if env.get("mode", "live") == "fixture":
        return []

    issues = []
    path_value = env.get("agent_kubeconfig_path")
    context = env.get("agent_context")
    evaluator_path = env.get("kubeconfig_path")
    if not isinstance(path_value, str) or not path_value.strip():
        issues.append("environment.agent_kubeconfig_path is required for live execution")
    if not isinstance(context, str) or not context.strip():
        issues.append("environment.agent_context is required for live execution")
    if not evaluator_path:
        issues.append("environment.kubeconfig_path is required for live execution")
    if issues:
        return issues

    path = Path(path_value).expanduser()
    try:
        resolved_agent = path.resolve(strict=True)
        stat = resolved_agent.stat()
    except OSError:
        return ["environment.agent_kubeconfig_path must name an existing readable file"]
    if not resolved_agent.is_file() or not os.access(resolved_agent, os.R_OK):
        issues.append("environment.agent_kubeconfig_path must name an existing readable file")
    if stat.st_mode & 0o077:
        issues.append("agent kubeconfig must not be accessible by group or other users")
    for key in ("workspace_dir", "artifact_dir"):
        directory = env.get(key)
        if directory:
            resolved_directory = Path(directory).resolve()
            if resolved_agent == resolved_directory or resolved_directory in resolved_agent.parents:
                issues.append(f"agent kubeconfig must be outside {key}")
    try:
        resolved_evaluator = Path(evaluator_path).expanduser().resolve(strict=True)
        evaluator_stat = resolved_evaluator.stat()
        if not resolved_evaluator.is_file() or not os.access(resolved_evaluator, os.R_OK):
            issues.append("environment.kubeconfig_path must name an existing readable file")
        if evaluator_stat.st_mode & 0o077:
            issues.append("evaluator kubeconfig must not be accessible by group or other users")
        if os.path.samestat(stat, evaluator_stat):
            issues.append("agent and evaluator kubeconfig paths must be different")
        for key in ("workspace_dir", "artifact_dir"):
            directory = env.get(key)
            if directory:
                resolved_directory = Path(directory).resolve()
                if resolved_evaluator == resolved_directory or resolved_directory in resolved_evaluator.parents:
                    issues.append(f"evaluator kubeconfig must be outside {key}")
    except OSError:
        issues.append("environment.kubeconfig_path must name an existing file for live execution")

    permissions = env.get("permissions")
    allowed_verbs = permissions.get("agent_allowed_verbs") if isinstance(permissions, dict) else None
    if (not isinstance(allowed_verbs, (list, tuple)) or not allowed_verbs
            or any(not isinstance(verb, str) or verb not in READ_ONLY_VERBS for verb in allowed_verbs)):
        issues.append("live diagnostic agent_allowed_verbs must contain only get, list, or watch")

    checks = env.get("agent_preflight_checks")
    if not isinstance(checks, list) or not checks:
        issues.append("environment.agent_preflight_checks must explicitly list required RBAC checks")
    else:
        allowed_gets = set()
        for index, check in enumerate(checks):
            if not isinstance(check, dict):
                issues.append(f"agent_preflight_checks[{index}] must be an object")
                continue
            verb, resource = check.get("verb"), check.get("resource")
            name, namespace = check.get("name"), check.get("namespace")
            expected = check.get("allowed", True)
            if not isinstance(verb, str) or (
                verb not in READ_ONLY_VERBS
                and not (expected is False and verb in WRITE_VERBS)
            ):
                issues.append(f"agent_preflight_checks[{index}] has an unsupported verb")
            if not isinstance(resource, str) or not _RESOURCE.fullmatch(resource):
                issues.append(f"agent_preflight_checks[{index}] needs a valid resource")
            if name is not None and (not isinstance(name, str) or not name.strip()):
                issues.append(f"agent_preflight_checks[{index}] has an invalid resource name")
            if namespace is not None and (not isinstance(namespace, str) or not namespace.strip()):
                issues.append(f"agent_preflight_checks[{index}] has an invalid namespace")
            if type(expected) is not bool:
                issues.append(f"agent_preflight_checks[{index}].allowed must be a boolean")
            if expected is True and isinstance(resource, str) and isinstance(namespace, str):
                if verb == "get" and isinstance(name, str) and name.strip():
                    allowed_gets.add((resource, namespace))
        if not allowed_gets:
            issues.append("agent_preflight_checks must allow a named-resource GET")
    if issues:
        return issues

    timeout = max(1, int(env.get("timeout_seconds") or 60))

    def invoke(argv: list[str]) -> subprocess.CompletedProcess:
        try:
            return run(argv, capture_output=True, text=True, timeout=timeout, check=False)
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError from None

    try:
        selected = invoke([
            "kubectl", "--kubeconfig", str(resolved_agent), "config", "current-context",
        ])
    except RuntimeError:
        return ["could not verify the agent kubeconfig context"]
    if selected.returncode != 0 or selected.stdout.strip() != context:
        issues.append("agent kubeconfig current-context does not match environment.agent_context")

    for index, check in enumerate(checks):
        argv = [
            "kubectl", "--kubeconfig", str(resolved_agent), "--context", context,
            "auth", "can-i", check["verb"],
            f"{check['resource']}/{check['name']}" if check.get("name") else check["resource"],
        ]
        if check.get("namespace"):
            argv.extend(["--namespace", check["namespace"]])
        try:
            result = invoke(argv)
        except RuntimeError:
            issues.append(f"could not complete agent RBAC check {index}")
            continue
        answer = result.stdout.strip().lower()
        if (answer, result.returncode) not in {("yes", 0), ("no", 0), ("no", 1)}:
            issues.append(f"agent RBAC check {index} returned no definitive authorization result")
            continue
        if (answer == "yes") is not check.get("allowed", True):
            expected = "allow" if check.get("allowed", True) else "deny"
            issues.append(f"agent RBAC check {index} did not {expected} the requested action")
    return issues


# Readable through get/list/watch yet able to execute, tunnel or expose secrets.
_UNSAFE_READ_RESOURCES = frozenset({
    "pods/exec", "pods/attach", "pods/portforward", "pods/proxy",
    "nodes/proxy", "services/proxy", "secrets",
})
_UNSAFE_SUBRESOURCES = frozenset({"exec", "attach", "portforward", "proxy"})
_SAFE_NON_RESOURCE_VERBS = frozenset({"get", "head", "options"})


def _string_list(value: Any) -> list[str] | None:
    """The value as a list of non-empty strings, or None if it is anything else."""
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        return None
    return value


def _unsafe_resource(resource: str) -> bool:
    # RBAC matches "*/exec" against pods/exec, so wildcards count as unsafe too.
    name, _, sub = resource.partition("/")
    return (resource in _UNSAFE_READ_RESOURCES or name in ("*", "secrets")
            or sub == "*" or sub in _UNSAFE_SUBRESOURCES)


def _unsafe_rule(rule: Any) -> bool:
    """True unless the rule is plainly read-only on safe resources (malformed = unsafe)."""
    if not isinstance(rule, dict):
        return True
    verbs = _string_list(rule.get("verbs"))
    resources = _string_list(rule.get("resources"))
    groups = rule.get("apiGroups")
    if groups is None:
        groups = [""]  # omitted: the core API group
    if (not verbs or not resources or not isinstance(groups, list)
            or not all(isinstance(g, str) for g in groups)):
        return True
    if any(_unsafe_resource(r) for r in resources):
        return True
    if set(verbs) <= READ_ONLY_VERBS:
        return False
    return not (set(verbs) == {"create"} and len(groups) == 1
                and all((groups[0], r) in _SELF_REVIEW_CREATES for r in resources))


def _unsafe_non_resource_rule(rule: Any) -> bool:
    if not isinstance(rule, dict):
        return True
    verbs = _string_list(rule.get("verbs"))
    return not verbs or not set(verbs) <= _SAFE_NON_RESOURCE_VERBS


def agent_write_permissions(environment: dict, *, run=subprocess.run,
                            rule_is_unsafe: Callable[[Any, str], bool] | None = None,
                            required: str = "a read-only identity is required") -> list[str]:
    """Ask the API server for the agent's effective rules in every namespace.

    The evaluator kubeconfig lists namespaces; the agent kubeconfig then runs a
    SelfSubjectRulesReview in each (cluster-wide bindings appear in all of
    them). Any write verb, wildcard, exec/attach/port-forward/proxy access,
    Secret read, or non-read access to a non-resource URL is an issue. Fails
    closed on an unreadable, malformed, or incomplete review. Rule contents are
    never returned. `rule_is_unsafe(rule, namespace)` replaces the read-only
    rule test (harness.live_gate allows its two gated writes this way).
    """
    unsafe = rule_is_unsafe or (lambda rule, _namespace: _unsafe_rule(rule))
    env = normalize(environment)
    path, context = env.get("agent_kubeconfig_path"), env.get("agent_context")
    evaluator, evaluator_context = env.get("kubeconfig_path"), env.get("context")
    if not all(isinstance(v, str) and v for v in (path, context, evaluator, evaluator_context)):
        return ["agent write check needs both kubeconfigs and contexts"]
    timeout = max(1, int(env.get("timeout_seconds") or 60))

    def call(argv, **kwargs):
        try:
            return run(argv, capture_output=True, text=True, timeout=timeout, check=False, **kwargs)
        except (OSError, subprocess.SubprocessError):
            return None

    listed = call(["kubectl", "--kubeconfig", str(Path(evaluator).expanduser()), "--context",
                   evaluator_context, "get", "namespaces", "-o", "jsonpath={.items[*].metadata.name}"])
    namespaces = listed.stdout.split() if listed is not None and listed.returncode == 0 else []
    if not namespaces:
        return ["could not list namespaces to check the agent's RBAC rules"]

    issues = []
    for namespace in namespaces:
        review = json.dumps({"apiVersion": "authorization.k8s.io/v1", "kind": "SelfSubjectRulesReview",
                             "spec": {"namespace": namespace}})
        result = call(["kubectl", "--kubeconfig", str(Path(path).expanduser()), "--context", context,
                       "create", "--validate=false", "-f", "-", "-o", "json"], input=review)
        try:
            status = json.loads(result.stdout)["status"] if result is not None and result.returncode == 0 else None
            rules = status["resourceRules"] if isinstance(status, dict) else None
            non_resource = (status.get("nonResourceRules") or []) if isinstance(status, dict) else None
        except (ValueError, KeyError, TypeError):
            rules = non_resource = None
        if not isinstance(rules, list) or not isinstance(non_resource, list):
            return [f"could not read the agent's effective RBAC rules in namespace {namespace}"]
        if status.get("incomplete") is not False:
            return [f"the agent's RBAC rules review is incomplete in namespace {namespace}"]
        if any(unsafe(rule, namespace) for rule in rules):
            issues.append(f"agent identity has write or exec access in namespace {namespace}")
        if any(_unsafe_non_resource_rule(rule) for rule in non_resource):
            issues.append(f"agent identity has non-read access to non-resource URLs ({namespace})")
    if issues:
        issues.append(required)
    return issues


# Kubeconfig fields that load credentials from outside the file (or run a
# program), so pinning the kubeconfig's bytes would not pin the credential.
_EXTERNAL_USER_FIELDS = ("exec", "auth-provider", "tokenFile", "client-certificate", "client-key")
_EXTERNAL_CLUSTER_FIELDS = ("certificate-authority",)


def external_credential_issues(environment: dict, *, run=subprocess.run) -> list[str]:
    """Require each kubeconfig to hold one context, one user and one cluster, all embedded.

    The agent receives the whole file, so every entry is checked, not just the
    selected context: a second context (say an admin one) could otherwise be
    used with --context. Uses `kubectl config view --raw` (no API request, no
    credential plugin runs). Never returns credential values.
    """
    env = normalize(environment)
    timeout = max(1, int(env.get("timeout_seconds") or 60))
    issues = []
    for path_key, context_key in (("kubeconfig_path", "context"),
                                  ("agent_kubeconfig_path", "agent_context")):
        path, context = env.get(path_key), env.get(context_key)
        if not isinstance(path, str) or not path or not isinstance(context, str) or not context:
            issues.append(f"{path_key} and {context_key} are required")
            continue
        try:
            result = run(["kubectl", "--kubeconfig", path, "config", "view", "--raw", "-o", "json"],
                         capture_output=True, text=True, timeout=timeout, check=True)
        except (OSError, subprocess.SubprocessError):
            issues.append(f"kubectl could not read {path_key}")
            continue
        try:
            config = json.loads(result.stdout)
            contexts = [c["name"] for c in config.get("contexts") or []]
            users = [u["user"] for u in config.get("users") or []]
            clusters = [c["cluster"] for c in config.get("clusters") or []]
        except (ValueError, KeyError, TypeError, AttributeError):
            issues.append(f"{path_key} is not a readable kubeconfig")
            continue
        if contexts != [context] or len(users) != 1 or len(clusters) != 1:
            issues.append(f"{path_key} must contain exactly one context ({context}), "
                          "one user and one cluster")
            continue
        user, cluster = users[0], clusters[0]
        if not isinstance(user, dict) or not isinstance(cluster, dict):
            issues.append(f"{path_key} is not a readable kubeconfig")
            continue
        external = [f for f in _EXTERNAL_USER_FIELDS if user.get(f)]
        external += [f for f in _EXTERNAL_CLUSTER_FIELDS if cluster.get(f)]
        if external:
            issues.append(f"{path_key} must embed its credentials; it references "
                          f"{', '.join(external)}")
    return issues


def file_digest(path: str | os.PathLike) -> str:
    """SHA-256 of a file's bytes plus its permission bits, used to pin a verified kubeconfig."""
    path = Path(path).expanduser()
    mode = path.stat().st_mode & 0o777
    return f"{hashlib.sha256(path.read_bytes()).hexdigest()}:{mode:o}"


@contextlib.contextmanager
def kind_cluster_lock(lock_directory: Path, identity: str) -> Iterator[None]:
    """Hold an exclusive, non-blocking lock on one verified Kind cluster.

    Unlike exclusive_kind_trial there is no quarantine: suites using this reset
    the fixture at the start of every trial, so a crashed trial leaves nothing
    the next one must restore. The OS releases the lock if the process dies.
    """
    if not re.fullmatch(r"[a-f0-9]{64}", identity):
        raise ValueError("expected a verified Kind identity digest")
    lock_directory = Path(lock_directory).expanduser()
    lock_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    stat = lock_directory.stat()
    if stat.st_uid != os.getuid() or stat.st_mode & 0o077:
        raise ValueError("Kind cluster locks require a private evaluator-owned directory")
    fd = os.open(lock_directory / f"{identity}.reset.lock",
                 os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("another evaluation is using this Kind cluster") from None
        yield
    finally:
        os.close(fd)


def verify_local_kind(environment: dict, *, run=subprocess.run) -> str:
    """Match both selected kubeconfigs to Kind's local endpoint and CA.

    This is a read-only identity check. It does not certify RBAC, authorize
    changes, or reset a fixture. Kind and kubectl output stay evaluator-private.
    """
    name = environment.get("kind_cluster")
    if (
        environment.get("mode") != "live" or environment.get("is_disposable") is not True
        or not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name)
    ):
        raise ValueError("live Kind verification requires an explicitly named disposable cluster")

    def read(argv, *, input_text=None):
        try:
            result = run(argv, input=input_text, capture_output=True, text=True, timeout=15, check=True)
            return result.stdout
        except (OSError, subprocess.SubprocessError):
            raise ValueError("could not verify the local Kind identity") from None

    def identity(config_args, *, input_text=None):
        try:
            config = json.loads(read(["kubectl", *config_args, "config", "view",
                                      "--minify", "--flatten", "--raw", "-o", "json"], input_text=input_text))
            cluster, = config["clusters"]
            details = cluster["cluster"]
            server = details["server"]
            endpoint = urlsplit(server)
            ca = details["certificate-authority-data"]
            if (
                endpoint.scheme != "https" or endpoint.hostname not in {"127.0.0.1", "::1"}
                or not endpoint.port or endpoint.username or endpoint.password
                or endpoint.path or endpoint.query or endpoint.fragment
                or details.get("insecure-skip-tls-verify") or details.get("proxy-url")
                or details.get("tls-server-name") or not isinstance(ca, str) or not ca
            ):
                raise ValueError
            return server, ca
        except (KeyError, TypeError, ValueError):
            raise ValueError("kubeconfig does not identify a TLS-verified local Kind endpoint") from None

    # Read Kind's independently exported kubeconfig on stdin without persisting
    # its admin credentials. kubectl config view performs no API requests.
    kind_config = read(["kind", "get", "kubeconfig", "--name", name])

    # Render the independently exported config through the same parser.
    def selected_identity(path, context):
        if not isinstance(path, str) or not path or not isinstance(context, str) or not context:
            raise ValueError("Kind verification requires both kubeconfigs and contexts")
        return identity(["--kubeconfig", str(Path(path).expanduser()), "--context", context])

    expected = identity(["--kubeconfig", "/dev/stdin"], input_text=kind_config)
    for path_key, context_key in (("kubeconfig_path", "context"),
                                  ("agent_kubeconfig_path", "agent_context")):
        if selected_identity(environment.get(path_key), environment.get(context_key)) != expected:
            raise ValueError("selected kubeconfig endpoint or CA differs from local Kind")
    return hashlib.sha256(json.dumps(expected).encode()).hexdigest()


@contextlib.contextmanager
def exclusive_kind_trial(
    lock_directory: Path, identity: str, *, verify_restored: Callable[[], bool]
) -> Iterator[None]:
    """Serialize a trial and quarantine its cluster if the trial or restore fails.

    Callers for the same cluster must share the evaluator lock directory and
    restore the fixture inside the context. The evaluator-owned verifier runs
    with the lock still held and must independently confirm restoration.
    """
    if not re.fullmatch(r"[a-f0-9]{64}", identity):
        raise ValueError("expected a verified Kind identity digest")
    lock_directory = Path(lock_directory).expanduser()
    lock_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    stat = lock_directory.stat()
    if stat.st_uid != os.getuid() or stat.st_mode & 0o077:
        raise ValueError("Kind trial locks require a private evaluator-owned directory")
    fd = os.open(lock_directory / f"{identity}.lock",
                 os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("another evaluation holds the Kind trial lock") from None
        if os.fstat(fd).st_size:
            raise ValueError("previous Kind trial did not complete verified restoration")
        os.write(fd, b"restore required\n")
        os.fsync(fd)
        yield
        if verify_restored() is not True:
            raise ValueError("Kind fixture restoration was not independently verified")
        os.ftruncate(fd, 0)
        os.fsync(fd)
    finally:
        os.close(fd)


def mutation_gate(environment: dict, fixture_id: str | None, target: str | None = None) -> list[str]:
    """Issues that forbid setup from changing the cluster. Empty == allowed.

    Checked here: allow_fixture_mutation, is_disposable, fixture in
    allowed_fixture_ids, an explicit context, and (when the suite passes one)
    the fixture target in allowed_targets ("Kind/namespace/name").

    Necessary, NOT sufficient. Not checked here, and the runner must enforce:
      * cluster identity: the context really is the disposable cluster;
      * verbs: setup gets a credential limited to permissions.fixture_allowed_verbs
        and the agent one limited to permissions.agent_allowed_verbs. Suites
        cannot see which API verbs kubectl issues, so verbs are enforced by RBAC
        on those credentials, not by this function;
      * isolation: a separate artifact_dir per run and arm (artifact_path adds
        run_id/arm when the environment sets them).
    """
    env = normalize(environment)
    issues = []
    if not env["allow_fixture_mutation"]:
        issues.append("fixture mutation not authorized (allow_fixture_mutation is not true)")
    if not env["is_disposable"]:
        issues.append("environment is not marked disposable")
    if fixture_id is not None and fixture_id not in env["allowed_fixture_ids"]:
        issues.append(f"fixture {fixture_id!r} is not in allowed_fixture_ids")
    if not env.get("context"):
        issues.append("no explicit Kubernetes context")
    if target is not None and env["allowed_targets"] and target not in env["allowed_targets"]:
        issues.append(f"target {target!r} is not in allowed_targets")
    return issues


@contextlib.contextmanager
def kube_env(environment: dict) -> Iterator[None]:
    """Point kubectl subprocesses at the evaluator kubeconfig for the duration.

    Suites call kubectl with --context; this makes --context resolve inside
    environment.kubeconfig_path instead of whatever ~/.kube/config is.
    """
    path = normalize(environment).get("kubeconfig_path")
    old = os.environ.get("KUBECONFIG")
    if path:
        os.environ["KUBECONFIG"] = str(path)
    try:
        yield
    finally:
        if path:
            if old is None:
                os.environ.pop("KUBECONFIG", None)
            else:
                os.environ["KUBECONFIG"] = old


def artifact_path(environment: dict, suite_id: str, case_id: str, name: str) -> Path:
    """Private evaluator file location:
    <artifact_dir>[/<run_id>][/<arm>]/<suite_id>/<case_id>/<name>.

    run_id and arm (skill | no_skill) are optional environment keys; when the
    runner sets them, repeated trials and the two arms never share files.
    """
    env = normalize(environment)
    base = env.get("artifact_dir")
    if not base:
        raise ValueError("environment.artifact_dir is required")
    p = Path(base)
    for key in ("run_id", "arm"):
        if env.get(key):
            p = p / str(env[key])
    p = p / suite_id / case_id / name
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def setup_result(status: str, scenario: dict, environment: dict, *, baseline_ref: str | None,
                 issues: list[str] | None = None, context: str | None = None,
                 namespace: str | None = None, agent_inputs: dict | None = None) -> dict:
    """Canonical SetupResult. status: READY | BLOCKED | UNKNOWN.

    agent_inputs (optional): what setup resolved for the agent run, e.g.
    {"prompt": <prompt with placeholders filled>, "kubeconfig": ..., "context": ...}.
    The runner uses agent_inputs["prompt"] instead of scenario["prompt"] when present.
    """
    if status not in ("READY", "BLOCKED", "UNKNOWN"):
        raise ValueError(f"bad setup status {status!r}")
    env = normalize(environment)
    return {
        "status": status,
        "suite_id": scenario.get("suite_id"),
        "case_id": scenario["case_id"],
        "fixture_id": (scenario.get("setup") or {}).get("fixture"),
        "baseline_ref": baseline_ref,
        "context": context if context is not None else env.get("context"),
        "namespace": namespace if namespace is not None else env.get("namespace"),
        "issues": list(issues or []),
        **({"agent_inputs": agent_inputs} if agent_inputs else {}),
    }
