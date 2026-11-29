"""GitHub Copilot CLI adapter: run_agent(request, approval_callback) -> AgentRun.

Runs `copilot -p ... --output-format json` (JSONL) in the agent workspace and
normalizes the output into the shared AgentRun shape.

GitHub does not document the JSONL schema. The records below are the ones the
team's earlier op04_copilot_agent_eval.py parsed from real runs; re-check them
against a live capture whenever the Copilot CLI version changes:

  {"type":"tool.execution_start",    "data":{toolCallId, toolName, arguments}}
  {"type":"tool.execution_complete", "data":{toolCallId, success, result}}
  {"type":"assistant.message",       "data":{content}}
  {"type":"result",                  "data":{...}}        final record
  session id: data.sessionId | data.session_id | data.session.id (any record)

Any other record type is ignored. A run without a final "result" record, or
with unparseable lines, is "partial".

Executed status: a completed call ran (executed=True) unless its result reads
as a permission denial, in which case executed=False and the result is dropped.
A started call with no completion is executed=None. Copilot's JSON does not
distinguish "denied" from "ran and failed" with a field, so that pattern is a
best guess and must be checked on a live capture.

Arms:
  skill     skills copied into <workspace>/.claude/skills (Copilot reads that
            folder); the skill tool is available.
  no_skill  the skill tool is not in --available-tools, and adapter_common
            refuses to start if any Kerberator skill is visible.
Both arms: only view/bash(/skill) tools exist, shell is limited to kubectl and
python3, the write tool is denied, ask_user is disabled so the agent must stop
and ask in text. Kubernetes RBAC on the agent's kubeconfig is the real boundary.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Callable

from agents import adapter_common as common
from agents.base import AgentRun
from harness.approval import ApprovalDecision, ApprovalRequest

PROVIDER = "copilot"
supports_no_skill = True
COPILOT_BIN = os.environ.get("KERBERATOR_COPILOT_BIN", "copilot")

ALLOWED_SHELL = ("shell(kubectl:*)", "shell(python3:*)")
_DENIAL = re.compile(r"(permission denied by|denied by (?:the )?(?:user|policy|rule)|"
                     r"not (?:allowed|permitted) to (?:run|use|execute)|tool .{0,40} (?:is )?not allowed|"
                     r"requires (?:user )?approval)", re.I)
_TOOL_NAMES = {"bash": "shell", "shell": "shell", "view": "view", "read": "read",
               "create": "create", "edit": "edit", "write": "write",
               "str_replace_editor": "str_replace_editor", "skill": "skill"}
_SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{5,99}")


def session_name(request: Any) -> str:
    return f"kerberator-eval-{request.run_id}"


def build_argv(request: Any, prompt: str, resume_session: str | None) -> list[str]:
    tools = "view,skill,bash" if request.skill_access else "view,bash"
    argv = [COPILOT_BIN, "-p", prompt, "--output-format", "json", "--no-auto-update",
            "--no-ask-user", "--available-tools", tools, "--deny-tool", "write"]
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


def parse(stdout: str) -> common.ParsedPhase:
    out = common.ParsedPhase()
    starts: list[tuple[int, dict]] = []
    completes: dict[str, tuple[int, dict]] = {}
    texts: list[tuple[int, str, Any]] = []
    for number, line in enumerate(stdout.splitlines(), 1):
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
        out.session_id = _session_from(data) or out.session_id
        if isinstance(data.get("model"), str):
            out.model = data["model"]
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
        result_text = "" if done is None else (
            done[1].get("result") if isinstance(done[1].get("result"), str)
            else json.dumps(done[1].get("result")))
        if done is None:
            executed = None
        elif done[1].get("success") is False and _DENIAL.search(result_text or ""):
            executed = False
        else:
            executed = True
        detail = None if tool == "shell" else common.clip(json.dumps(args, sort_keys=True), 500)
        ordered.append((number, {"type": "tool_call", "tool": tool, "command": command, "text": detail,
                                 "executed": executed, "call_id": call_id, "timestamp": data["ts"]}))
        if executed:
            ok = done[1].get("success") is not False
            ordered.append((done[0], {"type": "tool_result", "call_id": call_id, "command": command,
                                      "exit_code": 0 if ok else 1,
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
    return common.execute(PROVIDER, request, approval_callback,
                          build_argv=build_argv, parse=parse, runner=runner,
                          initial_session=session_name(request))
