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
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Iterator

REQUIRED_KEYS = ("workspace_dir", "artifact_dir", "kubeconfig_path", "context", "namespace",
                 "is_disposable", "allow_fixture_mutation", "allowed_fixture_ids",
                 "allowed_targets", "permissions", "timeout_seconds")
READ_ONLY_VERBS = frozenset({"get", "list", "watch"})
_RESOURCE = re.compile(r"^[A-Za-z0-9.*][A-Za-z0-9.*./-]*$")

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
        if resolved_agent == resolved_evaluator:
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
                and not (expected is False and verb in {"create", "update", "patch", "delete"})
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
        observed = result.returncode == 0 and result.stdout.strip().lower() == "yes"
        if observed is not check.get("allowed", True):
            expected = "allow" if check.get("allowed", True) else "deny"
            issues.append(f"agent RBAC check {index} did not {expected} the requested action")
    return issues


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
