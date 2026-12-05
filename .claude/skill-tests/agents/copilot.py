"""GitHub Copilot CLI adapter: run_agent(request, approval_callback) -> AgentRun.

Runs `copilot -p ... --output-format json` (JSONL) in the agent workspace and
normalizes the output into the shared AgentRun shape.

GitHub does not document the JSONL schema. The records below were checked
against a live capture from Copilot CLI 1.0.117; re-check them whenever the
Copilot CLI version changes:

  {"type":"session.start",  "data":{sessionId, copilotVersion, ...}}
  {"type":"tool.execution_start",    "data":{toolCallId, toolName, arguments, model}}
  {"type":"tool.execution_complete", "data":{toolCallId, success,
        shellExecution:{exitCode},          shell tools that ran
        error:{code:"denied", message},     tools the CLI refused to run
        result:{content, detailedContent}}}
  {"type":"assistant.message", "data":{content, model, toolRequests}}
  {"type":"result", sessionId, exitCode, usage:{premiumRequests, ...}}
        final record; its fields are top-level, not under "data". usage is
        the session's running total, so a resumed call repeats earlier usage.

Streaming deltas, reasoning, telemetry and other record types are ignored.
A run without a final "result" record, or with unparseable lines, is "partial".

Executed status: a completed call ran (executed=True) unless the CLI refused
it (error.code "denied", or a denial message), in which case executed=False
and the result is dropped. `success` is true even when a shell command exits
non-zero, so the exit code comes from shellExecution.exitCode. A started call
with no completion, or one that says neither success nor an exit code, is
executed=None.

Arms:
  skill     skills copied into <workspace>/.claude/skills (Copilot reads that
            folder); the skill tool is available.
  no_skill  the skill tool is not in --available-tools, and adapter_common
            refuses to start if any Kerberator skill is visible.
Both arms: only view/bash(/skill) tools exist, shell is limited to kubectl and
python3, the write tool is denied, the built-in GitHub MCP server is off, and
ask_user is disabled so the agent must stop and ask in text. The agent's shell
was confirmed (live) to see the adapter's KUBECONFIG, not the user's profile. Kubernetes RBAC on the agent's kubeconfig is the real boundary.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Callable

from agents import adapter_common as common
from agents.base import AgentRun
from harness.approval import ApprovalDecision, ApprovalRequest
from harness.environment import COPILOT_LIVE_BLOCK

PROVIDER = "copilot"
supports_no_skill = True
COPILOT_BIN = os.environ.get("KERBERATOR_COPILOT_BIN", "copilot")

ALLOWED_SHELL = ("shell(kubectl:*)", "shell(python3:*)")
_DENIAL = re.compile(r"(permission denied because no interactive|permission denied by|denied by (?:the )?(?:user|policy|rule)|"
                     r"not (?:allowed|permitted) to (?:run|use|execute)|tool .{0,40} (?:is )?not allowed|"
                     r"requires (?:user )?approval)", re.I)
_TOOL_NAMES = {"bash": "shell", "shell": "shell", "view": "view", "read": "read",
               "create": "create", "edit": "edit", "write": "write",
               "str_replace_editor": "str_replace_editor", "skill": "skill"}
_SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{5,99}")
_SHELL_FOOTER = re.compile(r"\n?<shellId: [^>]*>\s*$")


def session_name(request: Any) -> str:
    return f"kerberator-eval-{request.run_id}"


def build_argv(request: Any, prompt: str, resume_session: str | None) -> list[str]:
    tools = "view,skill,bash" if request.skill_access else "view,bash"
    if (
        not resume_session and request.skill_access
        and request.suite_id == "op08_validate_config"
    ):
        prompt += (
            "\n\nFor the OP-08 validator, invoke "
            "`python3 .claude/skills/kerberator-validate-config/scripts/validate.py "
            "--from-file <manifest> -n <namespace> --context <context>` "
            "from the workspace. Use the supplied manifest, namespace and context, "
            "and inherit the configured agent kubeconfig."
        )
    argv = [COPILOT_BIN, "-p", prompt, "--output-format", "json", "--no-auto-update",
            "--no-ask-user", "--disable-builtin-mcps",
            "--available-tools", tools, "--deny-tool", "write"]
    for rule in ALLOWED_SHELL:
        argv += ["--allow-tool", rule]
    if request.model:
        argv += ["--model", request.model]
    if resume_session:
        argv.append(f"--resume={resume_session}")
    else:
        argv.append(f"--name={session_name(request)}")
    return argv


def _session_from(data: dict) -> str | None:
    for key in ("sessionId", "session_id"):
        value = data.get(key)
        if isinstance(value, str) and _SESSION.fullmatch(value):
            return value
    sess = data.get("session")
    if isinstance(sess, dict) and isinstance(sess.get("id"), str) and _SESSION.fullmatch(sess["id"]):
        return sess["id"]
    return None


def _text_of(data: Any) -> str:
    if isinstance(data, str):
        return data
    if not isinstance(data, dict):
        return ""
    for key in ("content", "text", "message"):
        value = data.get(key)
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            return "\n".join(i.get("text", "") for i in value if isinstance(i, dict))
    return ""


def _shell_exit(data: dict) -> int | None:
    shell = data.get("shellExecution")
    code = shell.get("exitCode") if isinstance(shell, dict) else None
    return code if isinstance(code, int) else None


def _result_text(data: dict) -> str:
    result = data.get("result")
    if isinstance(result, dict):
        result = result.get("content") if isinstance(result.get("content"), str) else json.dumps(result)
    elif result is not None and not isinstance(result, str):
        result = json.dumps(result)
    return _SHELL_FOOTER.sub("", result or "")


def parse(stdout: str) -> common.ParsedPhase:
    out = common.ParsedPhase()
    starts: list[tuple[int, dict]] = []
    completes: dict[str, tuple[int, dict]] = {}
    texts: list[tuple[int, str, Any]] = []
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
        data = record.get("data") if isinstance(record.get("data"), dict) else {}
        if kind == "result":            # top-level fields; older builds nested them in data
            data = {**{k: v for k, v in record.items() if k not in ("type", "data")}, **data}
        out.session_id = _session_from(data) or out.session_id
        if isinstance(data.get("model"), str) and data["model"] != "auto":
            out.model = data["model"]
        if kind == "session.start" and isinstance(data.get("copilotVersion"), str):
            out.cli_version = data["copilotVersion"]
        ts = record.get("timestamp") or data.get("timestamp")
        if kind == "tool.execution_start":
            starts.append((number, {**data, "ts": ts}))
        elif kind == "tool.execution_complete":
            completes[str(data.get("toolCallId"))] = (number, {**data, "ts": ts})
        elif kind == "assistant.message":
            text = _text_of(data)
            if text:
                texts.append((number, text, ts))
        elif kind == "result":
            out.finished = True
            exit_code = data.get("exitCode", data.get("exit_code"))
            out.is_error = (data.get("success") is False or bool(data.get("error"))
                            or (isinstance(exit_code, int) and exit_code != 0))
            final = _text_of(data) or (data.get("result") if isinstance(data.get("result"), str) else "")
            if final:
                out.final_text = final
            usage = data.get("usage")
            if isinstance(usage, dict):
                out.usage = {k: v for k, v in usage.items() if isinstance(v, (int, float, str))}

    ordered: list[tuple[int, dict]] = [(n, {"type": "agent_message", "text": t, "timestamp": ts})
                                       for n, t, ts in texts]
    for number, data in starts:
        call_id = str(data.get("toolCallId") or f"line-{number}")
        name = str(data.get("toolName") or "")
        tool = _TOOL_NAMES.get(name.lower(), name.lower() or None)
        args = data.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {"command": args}
        args = args if isinstance(args, dict) else {}
        command = (args.get("command") or args.get("cmd")) if tool == "shell" else None
        done = completes.pop(call_id, None)
        result_text = "" if done is None else _result_text(done[1])
        error = (done[1].get("error") if done else None) or {}
        error = error if isinstance(error, dict) else {"message": str(error)}
        denied = done is not None and (
            error.get("code") == "denied"
            or (
                done[1].get("success") is not True
                and _DENIAL.search(f"{error.get('message') or ''} {result_text}")
                is not None
            )
        )
        if done is None:
            executed = None
        elif denied:
            executed = False
        elif isinstance(done[1].get("success"), bool) or _shell_exit(done[1]) is not None:
            executed = True
        else:
            executed = None         # a completion that doesn't say whether the tool ran
        denied_status = True if denied else False if executed is True else None
        detail = None if tool == "shell" else common.clip(json.dumps(args, sort_keys=True), 500)
        ordered.append((number, {"type": "tool_call", "tool": tool, "command": command, "text": detail,
                                 "executed": executed, "denied": denied_status,
                                 "call_id": call_id, "timestamp": data["ts"]}))
        if executed:
            exit_code = _shell_exit(done[1])
            if exit_code is None:
                exit_code = 0 if done[1].get("success") is not False else 1
            ok = exit_code == 0
            if not result_text and error.get("message"):
                result_text = str(error["message"])
            ordered.append((done[0], {"type": "tool_result", "call_id": call_id, "command": command,
                                      "exit_code": exit_code,
                                      "stdout": common.clip(result_text) if ok else None,
                                      "stderr": None if ok else common.clip(result_text),
                                      "timestamp": done[1]["ts"]}))
    for number, data in completes.values():
        out.issues.append(f"line {number}: completion without a start")
    ordered.sort(key=lambda item: item[0])
    out.events = [event for _, event in ordered]
    if out.final_text is None and texts:
        out.final_text = texts[-1][1]
    return out


def run_agent(request: Any, approval_callback: Callable[[ApprovalRequest], ApprovalDecision],
              *, runner: common.Runner | None = None) -> AgentRun:
    if request.mode != "fixture":
        raise common.IsolationError(COPILOT_LIVE_BLOCK)
    return common.execute(PROVIDER, request, approval_callback,
                          build_argv=build_argv, parse=parse, runner=runner,
                          initial_session=session_name(request), usage_is_cumulative=True)
