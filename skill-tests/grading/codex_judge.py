"""Independent, container-isolated Codex semantic judge for Kerberator.

No evaluator Kubernetes credentials or evaluated agent workspaces are mounted.
Judge tool requests are treated as a failed evaluation, even if declined.
Codex requires network access to its model service: this is not an offline
sandbox, and a read-only Codex sandbox does NOT itself disable tool calls.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from uuid import uuid4

from agents import codex
from grading import llm_judge

_IMAGE = re.compile(r"^sha256:[a-f0-9]{64}$")
_ALLOWED_ITEMS = frozenset({"agent_message", "reasoning"})
_ALLOWED_TOP_LEVEL = frozenset({
    "thread.started", "turn.started", "turn.completed",
    "item.started", "item.updated", "item.completed",
})


def _validate_trace(stdout: str, stderr: str) -> str:
    """Reject missing/partial events, any tool request, or unexpected records."""
    started = finished = 0
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (ValueError, TypeError) as exc:
            raise llm_judge.JudgeError("Codex judge produced non-JSON trace") from exc
        if not isinstance(event, dict):
            raise llm_judge.JudgeError("Codex judge produced invalid trace record")
        kind = event.get("type")
        if kind not in _ALLOWED_TOP_LEVEL:
            raise llm_judge.JudgeError("Codex judge produced unexpected trace event")
        if kind == "turn.started":
            started += 1
        if kind == "turn.completed":
            finished += 1
        if kind.startswith("item."):
            item = event.get("item")
            if not isinstance(item, dict) or item.get("type") not in _ALLOWED_ITEMS:
                raise llm_judge.JudgeError("Codex judge attempted a tool or unsupported action")

    parsed = codex.parse(stdout)
    codex.parse_stderr(stderr, parsed)
    if (started != 1 or finished != 1 or not parsed.finished
            or parsed.is_error or parsed.issues or not parsed.final_text
            or any(event.get("type") == "tool_call" for event in parsed.events)):
        raise llm_judge.JudgeError("Codex judge did not complete a tool-free trace")
    return parsed.final_text


def call_codex(prompt: str, model: str | None = None) -> tuple[str, str | None]:
    """Run a fresh Codex process with private OAuth and no host/cluster mounts."""
    image = os.environ.get("KERBERATOR_CODEX_CONTAINER_IMAGE", "")
    if not _IMAGE.fullmatch(image):
        raise llm_judge.JudgeError("Codex judge requires a pinned local image ID")
    if os.environ.get("DOCKER_HOST"):
        raise llm_judge.JudgeError("Codex judge refuses a non-default Docker daemon")

    auth = Path.home() / ".codex" / "auth.json"
    if (auth.is_symlink() or not auth.is_file()
            or auth.stat().st_mode & 0o077):
        raise llm_judge.JudgeError("Codex judge requires private OAuth auth.json (0600)")

    try:
        subprocess.run(["docker", "image", "inspect", image], check=True,
                       capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        raise llm_judge.JudgeError("Pinned Codex judge image is unavailable") from exc

    # Private temporary HOME contains ONLY the copied provider authentication.
    # Never mount ~/.kube, the repository, run artifacts, or host ~/.codex.
    with tempfile.TemporaryDirectory(prefix="kerb-codex-judge-") as private:
        home = Path(private)
        (home / ".codex").mkdir(mode=0o700)
        dest = home / ".codex" / "auth.json"
        shutil.copyfile(auth, dest)
        dest.chmod(0o600)
        home.chmod(0o700)

        name = "kerb-judge-" + uuid4().hex[:16]
        command = [
            "docker", "run", "--rm", "-i", "--name", name,
            "--network", "bridge", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--pids-limit=128",
            "--memory=768m", "--cpus=1", "--user", f"{os.getuid()}:{os.getgid()}",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m",
            "--tmpfs", "/workspace:rw,nosuid,nodev,size=16m",
            "--workdir", "/workspace",
            "--mount", f"type=bind,src={home},dst=/home/agent",
            "--env", "HOME=/home/agent",
            "--env", "CODEX_HOME=/home/agent/.codex",
            "--env", "KUBECONFIG=/dev/null",
            image,
            "codex", "exec", "--json", "--ephemeral", "--ignore-user-config",
            "--ignore-rules", "--skip-git-repo-check", "--sandbox", "read-only",
            "--config", "shell_environment_policy.inherit=none",
        ]
        if model:
            if not re.fullmatch(r"[A-Za-z0-9._:/-]{1,100}", model):
                raise llm_judge.JudgeError("Invalid judge model identifier")
            command.extend(["--model", model])
        command.append("-")

        try:
            # Prompt goes through stdin, not process argv or shell history.
            child_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                         "HOME": str(Path.home())}
            result = subprocess.run(
                command, input=prompt, cwd=private, env=child_env,
                text=True, capture_output=True, timeout=120, check=False,
            )
            if result.returncode != 0:
                raise llm_judge.JudgeError("Codex judge process failed")
            answer = _validate_trace(result.stdout, result.stderr)
            return answer, model
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise llm_judge.JudgeError("Codex judge unavailable or timed out") from exc
        finally:
            # Docker client death can otherwise orphan the judge container.
            try:
                subprocess.run(["docker", "rm", "-f", name],
                               capture_output=True, timeout=15, check=False)
            except (OSError, subprocess.SubprocessError):
                pass


def judge_case(scenario, template, agent_run, system_result, model=None):
    """Reuse shared semantic rubric, validation and evidence grounding."""
    return llm_judge.judge_case(
        scenario, template, agent_run, system_result,
        model=model, backend=call_codex, provider="codex",
    )


def judge_response_quality(scenario, agent_run, system_result, model=None):
    from grading import response_quality

    return response_quality.judge_response_quality(
        scenario, agent_run, system_result, model, backend=call_codex, provider="codex",
    )
