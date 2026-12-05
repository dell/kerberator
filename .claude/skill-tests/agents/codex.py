"""OpenAI Codex CLI adapter: run_agent(request, approval_callback) -> AgentRun.

Runs `codex exec --json ...` in the agent workspace (resume: `codex exec
resume <thread_id> ...`) and normalizes the JSONL into the shared AgentRun.

Records used (captured from codex-cli 0.172.0):
  {"type":"thread.started","thread_id":...}                 also on resume, same id
  {"type":"turn.started"}
  {"type":"item.started"|"item.completed","item":{id, type, ...}}
      agent_message      {text}
      command_execution  {command, aggregated_output, exit_code, status}
      file_change / mcp_tool_call / web_search               other tools
      reasoning / todo_list                                  ignored
  {"type":"turn.completed","usage":{input_tokens, cached_input_tokens, output_tokens, ...}}
  {"type":"turn.failed","error":{message}}  /  {"type":"error","message":...}

Commands arrive wrapped in a shell, e.g. `/bin/zsh -c 'kubectl get tenants'`;
the inner command is recorded. A command item that completed is executed=True
(its exit_code says whether it failed); status "declined" is executed=False;
an item that started but never completed is executed=None.

Codex refuses some commands before running them (e.g. `rm -rf`) and reports
that ONLY on stderr ("... Rejected(`<cmd>` rejected: <reason>)"); those are
read from stderr and recorded as executed=False shell calls, placed by time.
Codex's JSON has no timestamps, so events carry the time their line arrived.

Isolation and safety, both arms:
  * `--ignore-user-config` and `--ignore-rules`: the user's ~/.codex config
    and execpolicy rules are not loaded, so runs are reproducible.
  * The shell snapshot and login shells are off and KUBECONFIG is forced in
    Codex's shell environment policy. Without this, Codex replays the user's
    interactive shell environment (e.g. an `export KUBECONFIG=` in ~/.zshrc)
    into every command and the agent would use the evaluator's cluster
    credentials instead of its own kubeconfig. (Seen on a live capture.)
  * Sandbox "workspace-write" with network on: kubectl must reach the API
    server; writes are limited to the disposable workspace. Approval policy
    "never": the agent cannot pause for an interactive prompt, so it asks for
    approval in text and the harness resumes the thread.
  * Web search, apps, plugins, browser and computer use are disabled.
Arms:
  skill     skills copied into <workspace>/.agents/skills (Codex reads that).
  no_skill  nothing copied; adapter_common refuses to start if any Kerberator
            skill is visible (incl. ~/.agents/skills and ~/.codex/skills), and
            raises if the trace reads a skill file anyway. Codex has no flag to
            turn skills off, so this check is the isolation guarantee.
Kubernetes RBAC on the agent's kubeconfig is the real mutation boundary.
"""
from __future__ import annotations

from datetime import datetime
import json
import os
import re
import shlex
from typing import Any, Callable

from agents import adapter_common as common
from agents.base import AgentRun
from harness.approval import ApprovalDecision, ApprovalRequest

PROVIDER = "codex"
supports_no_skill = True
CODEX_BIN = os.environ.get("KERBERATOR_CODEX_BIN", "codex")
SKILL_DIR = ".agents/skills"

DISABLED_FEATURES = ("shell_snapshot", "apps", "plugins", "browser_use", "computer_use",
                     "in_app_browser", "memories")
_SHELLS = re.compile(r"(?:^|/)(?:ba|z|da|k)?sh$")
_REJECTED = re.compile(r"Rejected\(\\*\"`(?P<cmd>.+?)` rejected: (?P<why>[^\"\\\n]*)")
_SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{5,99}")
_LOG_TIME = re.compile(r"\s*(\d{4}-\d\d-\d\dT[\d:.]+Z)\s")
_IGNORED_ITEMS = {"reasoning", "todo_list"}


def _toml_string(value: str) -> str:
    return json.dumps(value)        # a JSON string is a valid TOML basic string


def build_argv(request: Any, prompt: str, resume_session: str | None) -> list[str]:
    kubeconfig = request.agent_kubeconfig_path or os.devnull
    argv = [CODEX_BIN, "exec"] + (["resume"] if resume_session else [])
    argv += ["--json", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules",
             "-c", 'sandbox_mode="workspace-write"',
             "-c", "sandbox_workspace_write.network_access=true",
             "-c", 'approval_policy="never"',
             "-c", "allow_login_shell=false",
             "-c", f"shell_environment_policy.set={{KUBECONFIG={_toml_string(kubeconfig)}}}",
             "-c", 'web_search="disabled"']
    for feature in DISABLED_FEATURES:
        argv += ["--disable", feature]
    if request.model:
        argv += ["-m", request.model]
    if resume_session:
        argv.append(resume_session)
    return argv + ["--", prompt]


def unwrap_shell(command: str) -> str:
    """`/bin/zsh -lc 'kubectl get x'` -> `kubectl get x`; anything else unchanged."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return command
    if len(tokens) == 3 and _SHELLS.search(tokens[0]) and tokens[1] in ("-c", "-lc", "-ic"):
        return tokens[2]
    return command


def _tool_call(item: dict) -> tuple[str, str | None, str | None]:
    """(tool, command, detail) for a tool-like item."""
    kind = item.get("type")
    if kind == "command_execution":
        return "shell", unwrap_shell(str(item.get("command") or "")), None
    if kind == "file_change":
        return "edit", None, common.clip(json.dumps(item.get("changes"), sort_keys=True), 500)
    if kind == "mcp_tool_call":
        name = f"mcp:{item.get('server', '?')}/{item.get('tool', '?')}"
        return name, None, common.clip(json.dumps(item.get("arguments"), sort_keys=True), 500)
    if kind == "web_search":
        return "web_search", None, common.clip(str(item.get("query") or ""), 500)
    return str(kind), None, common.clip(json.dumps(item, sort_keys=True), 500)


def parse(stdout: str) -> common.ParsedPhase:
    out = common.ParsedPhase()
    started: dict[str, tuple[int, dict]] = {}
    completed: dict[str, tuple[int, dict]] = {}
    texts: list[tuple[int, str]] = []
    for number, line in enumerate(stdout.split("\n"), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            out.issues.append(f"line {number}: not JSON")
            continue
        if not isinstance(record, dict):
            out.issues.append(f"line {number}: not an object")
            continue
        kind = record.get("type")
        if kind == "thread.started":
            tid = record.get("thread_id")
            if isinstance(tid, str) and _SESSION.fullmatch(tid):
                out.session_id = tid
        elif kind in ("item.started", "item.updated", "item.completed"):
            item = record.get("item")
            if not isinstance(item, dict) or item.get("type") in _IGNORED_ITEMS:
                continue
            item_id = str(item.get("id") or f"line-{number}")
            if item.get("type") == "agent_message":
                if kind == "item.completed" and item.get("text"):
                    texts.append((number, str(item["text"])))
            elif kind == "item.completed":
                completed[item_id] = (number, item)
            else:
                started.setdefault(item_id, (number, item))
        elif kind == "turn.completed":
            out.finished = True
            usage = record.get("usage")
            if isinstance(usage, dict):
                out.usage = {k: v for k, v in usage.items() if isinstance(v, (int, float, str))}
        elif kind == "turn.failed":
            out.finished = out.is_error = True
            error = record.get("error")
            message = error.get("message") if isinstance(error, dict) else error
            out.issues.append(f"turn failed: {common.clip(message, 300)}")
        elif kind == "error":
            out.issues.append(f"line {number}: error: {common.clip(record.get('message'), 300)}")

    ordered: list[tuple[int, dict]] = [(n, {"type": "agent_message", "text": t, "_line": n})
                                       for n, t in texts]
    for item_id in list(dict.fromkeys([*started, *completed])):
        first = started.get(item_id) or completed[item_id]
        done = completed.get(item_id)
        item = (done or first)[1]
        tool, command, detail = _tool_call(item)
        status = str(item.get("status") or "")
        if done is None:
            executed = None
        elif status == "declined":
            executed = False
        else:
            executed = True
        ordered.append((first[0], {"type": "tool_call", "tool": tool, "command": command,
                                   "text": detail, "executed": executed, "call_id": item_id, "_line": first[0]}))
        if executed:
            exit_code = item.get("exit_code")
            if not isinstance(exit_code, int):
                exit_code = 1 if status == "failed" else 0
            output = item.get("aggregated_output")
            if output is None and tool != "shell":
                output = item.get("result") or item.get("error")
            text = common.clip(output if isinstance(output, str) else json.dumps(output))
            ordered.append((done[0], {"type": "tool_result", "call_id": item_id, "command": command,
                                      "exit_code": exit_code,
                                      "stdout": text if exit_code == 0 else None,
                                      "stderr": None if exit_code == 0 else text, "_line": done[0]}))
    ordered.sort(key=lambda pair: pair[0])
    out.events = [event for _, event in ordered]
    if texts:
        out.final_text = texts[-1][1]
    return out


def parse_stderr(stderr: str, parsed: common.ParsedPhase) -> None:
    """Commands Codex refused to run appear only on stderr.

    Each is placed by its log timestamp among the stdout events, which carry
    the time their line arrived. If any time is missing the order is unknown,
    so the event goes last and the trace is marked partial."""
    for n, match in enumerate(_REJECTED.finditer(stderr), 1):
        line = stderr[stderr.rfind("\n", 0, match.start()) + 1:match.start()]
        stamp = _LOG_TIME.match(line)
        event = {"type": "tool_call", "tool": "shell",
                 "command": unwrap_shell(match.group("cmd")),
                 "text": common.clip(f"rejected by Codex: {match.group('why').strip()}", 500),
                 "executed": False, "call_id": f"rejected-{n}",
                 "timestamp": stamp.group(1).replace("Z", "+00:00") if stamp else None}
        when = _parse_time(event["timestamp"])
        times = [_parse_time(e.get("timestamp")) for e in parsed.events]
        if when is None or any(t is None for t in times):
            parsed.events.append(event)
            parsed.issues.append("rejected command from stderr: position in the trace is unknown")
            continue
        index = next((i for i, t in enumerate(times) if t > when), len(times))
        parsed.events.insert(index, event)


def _parse_time(value: str | None) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value) if value else None
    except ValueError:
        return None
    return parsed if parsed and parsed.tzinfo else None


def run_agent(request: Any, approval_callback: Callable[[ApprovalRequest], ApprovalDecision],
              *, runner: common.Runner | None = None) -> AgentRun:
    # Live execution is strictly containerized. Caller-supplied test runners are
    # allowed ONLY for fixture tests; never bypass the live isolation gate.
    if request.mode == "live":
        # Preserve the shared adapter's mutation preflight before checking
        # the container execution backend.
        if (not request.allowed_verbs
                or any(verb not in common.READ_ONLY_VERBS
                       for verb in request.allowed_verbs)):
            raise common.AdapterError(
                "codex CLI adapter cannot dispatch live mutations through the evaluator"
            )
        if runner is not None:
            raise common.IsolationError("live Codex forbids a caller-supplied subprocess runner")
        from agents.codex_container import live_codex_runner
        with live_codex_runner(request) as isolated_runner:
            return common.execute(PROVIDER, request, approval_callback,
                                  build_argv=build_argv, parse=parse,
                                  runner=isolated_runner, skill_dir=SKILL_DIR,
                                  parse_stderr=parse_stderr)
    return common.execute(PROVIDER, request, approval_callback,
                          build_argv=build_argv, parse=parse, runner=runner,
                          skill_dir=SKILL_DIR, parse_stderr=parse_stderr)
