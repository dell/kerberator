"""Fail-closed Docker execution for *live*, read-only Codex evaluations.

The evaluator runs outside Docker; only a disposable workspace, short-lived
read-only Kubernetes credential, and private Codex auth are accessible inside.
This is not a mutation approval mechanism. An authenticated Docker daemon and
its host are trusted; do NOT mount the Docker socket or the evaluator's home.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import ipaddress
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from urllib.parse import urlparse
from uuid import uuid4

from agents import adapter_common as common

_IMAGE = re.compile(r"^(?:[a-zA-Z0-9._:/-]+@)?sha256:[a-f0-9]{64}$")
_KUBE_IN_CONTAINER = "/run/agent-kubeconfig"
_WORKSPACE_IN_CONTAINER = "/workspace"
_HOME_IN_CONTAINER = "/home/agent"


def _file(path: str, label: str) -> Path:
    original = Path(path).expanduser()
    if original.is_symlink():
        raise common.IsolationError(f"{label} must not be a symlink")
    p = original.resolve(strict=True)
    if not p.is_file():
        raise common.IsolationError(f"{label} must be an ordinary file")
    if p.stat().st_mode & 0o077:
        raise common.IsolationError(f"{label} must have mode 0600 or stricter")
    return p



def _check_kubeconfig(path: Path, namespace: str, image: str) -> None:
    """Validate TLS settings and test RBAC inside the isolated container."""
    try:
        result = subprocess.run(
            ["kubectl", "--kubeconfig", str(path),
             "config", "view", "--minify", "-o", "json"],
            capture_output=True, text=True, timeout=10, check=True,
        )
        config = json.loads(result.stdout)
        cluster = config["clusters"][0]["cluster"]
        uri = urlparse(cluster["server"])

        if uri.scheme != "https" or not uri.hostname:
            raise ValueError("HTTPS Kubernetes endpoint required")
        if uri.hostname.lower() == "localhost":
            raise ValueError("loopback Kubernetes endpoint prohibited")
        if cluster.get("insecure-skip-tls-verify"):
            raise ValueError("TLS verification cannot be disabled")
        try:
            address = ipaddress.ip_address(uri.hostname)
        except ValueError:
            pass
        else:
            if address.is_loopback:
                raise ValueError("loopback Kubernetes endpoint prohibited")
    except (OSError, subprocess.SubprocessError, ValueError,
            KeyError, IndexError, json.JSONDecodeError) as exc:
        raise common.IsolationError(
            "invalid container Kubernetes configuration"
        ) from exc

    checks = (
        ("get", "tenants", "yes"),
        ("delete", "principals", "no"),
        ("get", "secrets", "no"),
        ("patch", "tenants", "no"),
    )
    for verb, resource, expected in checks:
        command = [
            "docker", "run", "--rm",
            "--network", "kind",
            "--user", f"{os.getuid()}:{os.getgid()}",
            "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--mount",
            f"type=bind,src={path},dst={_KUBE_IN_CONTAINER},readonly",
            "--entrypoint", "kubectl",
            image,
            "--kubeconfig", _KUBE_IN_CONTAINER,
            "--request-timeout=5s",
            "auth", "can-i", verb, resource, "-n", namespace,
        ]
        try:
            probe = subprocess.run(
                command, capture_output=True, text=True, timeout=20
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise common.IsolationError(
                "container Kubernetes RBAC preflight failed"
            ) from exc

        if probe.returncode not in (0, 1) or probe.stdout.strip() != expected:
            raise common.IsolationError(
                f"container RBAC check failed for {verb} {resource}: "
                f"expected {expected}"
            )


def _container_argv(argv: list[str], workspace: Path, home: Path,
                    kubeconfig: Path, image: str, name: str) -> list[str]:
    """Build the entire Docker invocation; never use a host shell."""
    if not argv or Path(argv[0]).name != "codex" or "exec" not in argv[:3]:
        raise common.IsolationError("isolated Codex runner received an unexpected command")
    # The CLI's shell policy must name the *in-container* restricted credential.
    forwarded = ["codex", *argv[1:]]
    replaced = False
    for i, arg in enumerate(forwarded):
        if arg.startswith("shell_environment_policy.set="):
            forwarded[i] = 'shell_environment_policy.set={KUBECONFIG="' + _KUBE_IN_CONTAINER + '"}'
            replaced = True
    if not replaced:
        raise common.IsolationError("Codex command lacks enforced KUBECONFIG policy")
    # Docker is the outer execution sandbox. The nested Codex Linux
    # sandbox cannot create user namespaces in this restricted container.
    # Only rewrite the command within this container-only launcher.
    sandbox_setting = 'sandbox_mode="workspace-write"'
    if forwarded.count(sandbox_setting) != 1:
        raise common.IsolationError(
            "Unexpected Codex sandbox configuration"
        )
    forwarded[forwarded.index(sandbox_setting)] = (
        'sandbox_mode="danger-full-access"'
    )
    if not all(flag in forwarded for flag in ("--ignore-user-config", "--ignore-rules")):
        raise common.IsolationError("Codex command lacks config isolation flags")
    return [
        "docker", "run", "--rm", "--name", name,
        "--network", "kind", "--read-only", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--pids-limit=128",
        "--memory=768m", "--cpus=1", "--user", f"{os.getuid()}:{os.getgid()}",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m",
        "--workdir", _WORKSPACE_IN_CONTAINER,
        "--mount", f"type=bind,src={workspace},dst={_WORKSPACE_IN_CONTAINER}",
        "--mount", f"type=bind,src={home},dst={_HOME_IN_CONTAINER}",
        "--mount", f"type=bind,src={kubeconfig},dst={_KUBE_IN_CONTAINER},readonly",
        "--env", f"HOME={_HOME_IN_CONTAINER}",
        "--env", f"KUBECONFIG={_KUBE_IN_CONTAINER}",
        image, *forwarded,
    ]


@contextmanager
def live_codex_runner(request):
    """Yield a CliResult-compatible runner, one private HOME for all resume phases.

    Requires an immutable, locally available Docker image containing Codex,
    Python 3, kubectl and kubectl-krb. The launcher mounts a private home
    and restricted kubeconfig. No automatic fallback to host subprocess.
    """
    image = os.environ.get("KERBERATOR_CODEX_CONTAINER_IMAGE", "")
    if not _IMAGE.fullmatch(image):
        raise common.IsolationError(
            "live Codex requires KERBERATOR_CODEX_CONTAINER_IMAGE pinned to sha256 digest/image ID"
        )
    if request.mode != "live" or not request.agent_kubeconfig_path:
        raise common.IsolationError("container runner requires live read-only agent credentials")
    if not request.allowed_verbs or any(v not in ("get", "list", "watch") for v in request.allowed_verbs):
        raise common.IsolationError("container runner refuses non-read-only permissions")
    if os.getuid() == 0:
        raise common.IsolationError("live Codex requires a non-root evaluator UID")

    if os.environ.get("DOCKER_HOST"):
        raise common.IsolationError("live Codex refuses non-default Docker daemon endpoint")
    workspace = Path(request.workspace_dir).resolve(strict=True)
    if not workspace.is_dir():
        raise common.IsolationError("agent workspace must exist")
    credential = _file(request.agent_kubeconfig_path, "agent kubeconfig")
    if workspace == credential.parent or workspace in credential.parents:
        raise common.IsolationError("agent kubeconfig cannot be located inside workspace")
    try:
        subprocess.run(["docker", "image", "inspect", image],
                       capture_output=True, check=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        raise common.IsolationError("pinned Codex image unavailable; refusing live execution") from exc
    # The evaluator checks the host-reachable kubeconfig. The isolated
    # agent uses the container-reachable equivalent of that identity.
    container_path = os.environ.get(
        "KERBERATOR_CODEX_CONTAINER_KUBECONFIG",
        request.agent_kubeconfig_path,
    )
    container_credential = _file(container_path, "container agent kubeconfig")

    def identity(path):
        result = subprocess.run(
            ["kubectl", "--kubeconfig", str(path),
             "config", "view", "--minify", "--flatten", "--raw", "-o", "json"],
            capture_output=True, text=True, check=True, timeout=10,
        )
        data = json.loads(result.stdout)
        return data["users"][0]["user"], data["clusters"][0]["cluster"]

    try:
        host_user, host_cluster = identity(credential)
        container_user, container_cluster = identity(container_credential)
        if (not host_user.get("token")
                or host_user != container_user
                or not host_cluster.get("certificate-authority-data")
                or host_cluster["certificate-authority-data"]
                   != container_cluster.get("certificate-authority-data")):
            raise ValueError("restricted credentials or cluster CA differ")
    except (OSError, subprocess.SubprocessError, ValueError,
            KeyError, IndexError, TypeError) as exc:
        raise common.IsolationError(
            "host and container agent identities do not match"
        ) from exc

    _check_kubeconfig(container_credential, request.namespace, image)

    # Use private, ephemeral provider auth. Never share ~/.codex or the host HOME.
    auth = Path.home() / ".codex" / "auth.json"
    if not auth.is_file() and not os.environ.get("OPENAI_API_KEY"):
        raise common.IsolationError("Codex requires private auth.json or OPENAI_API_KEY")
    if auth.is_file():
        auth = _file(str(auth), "Codex auth")

    with tempfile.TemporaryDirectory(prefix="kerb-codex-home-") as private_home:
        home = Path(private_home)
        (home / ".codex").mkdir(mode=0o700)
        if auth.is_file():
            shutil.copyfile(auth, home / ".codex" / "auth.json")
            (home / ".codex" / "auth.json").chmod(0o600)
        counter = 0

        def runner(argv: list[str], cwd: str, env: dict, timeout: float) -> common.CliResult:
            nonlocal counter
            if Path(cwd).resolve() != workspace:
                raise common.IsolationError("Codex working directory differs from isolated workspace")
            counter += 1
            name = f"kerb-eval-{uuid4().hex[:16]}"
            docker_argv = _container_argv(argv, workspace, home, container_credential, image, name)
            # Deliberately pass no host path to Codex; only Docker receives binds.
            # Auth via environment is supported without putting its value on argv.
            child_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(Path.home()),
                "DOCKER_HOST": os.environ.get("DOCKER_HOST", ""),
            }
            # Prefer OAuth auth.json. For API key auth, Docker forwards it by name
            # from its client environment, not as a literal command-line secret.
            if os.environ.get("OPENAI_API_KEY"):
                child_env["OPENAI_API_KEY"] = os.environ["OPENAI_API_KEY"]
                docker_argv.insert(docker_argv.index(image), "OPENAI_API_KEY")
                docker_argv.insert(docker_argv.index(image) - 1, "--env")
            try:
                return common.run_cli(docker_argv, str(workspace), child_env, timeout)
            finally:
                # Killing the docker client on timeout can orphan the container.
                subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=15, check=False)

        yield runner
