"""Claude Code adapter: run_agent(request, approval_callback) -> AgentRun.

Runs `claude -p ... --output-format stream-json --verbose` in the agent
workspace and normalizes the stream into the shared AgentRun shape.

Stream records used (captured from Claude Code 2.1.x):
  {"type":"system","subtype":"init", session_id, model, claude_code_version, ...}
  {"type":"assistant","message":{"content":[{"type":"text",text} |
                                          {"type":"tool_use",id,name,input}]}}
  {"type":"user","message":{"content":[{"type":"tool_result",tool_use_id,content,is_error}]}}
  {"type":"system","subtype":"permission_denied", tool_use_id, tool_name}
  {"type":"result", subtype, is_error, result, session_id, usage, total_cost_usd,
                    permission_denials:[{tool_use_id,...}]}

A tool_use is executed=True when its tool_result arrives and it was not
denied; executed=False when Claude Code denied it (no result event is kept,
because the denial text is not tool output); executed=None when neither was
seen (the trace is then not complete).

Arms:
  skill     skills copied into <workspace>/.claude/skills; the Skill tool allowed.
  no_skill  --disable-slash-commands (disables all skills), Skill tool denied,
            and adapter_common refuses to start if any Kerberator skill is visible.
Both arms: --permission-mode dontAsk with an explicit allow list, user
settings and MCP servers not loaded, file-writing tools denied. Kubernetes
RBAC on the agent's own kubeconfig is still the real mutation boundary.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Callable

from agents import adapter_common as common
from agents.base import AgentRun
from harness.approval import ApprovalDecision, ApprovalRequest

PROVIDER = "claude"
supports_no_skill = True
CLAUDE_BIN = os.environ.get("KERBERATOR_CLAUDE_BIN", "claude")

# Read-only shell helpers agents habitually chain with kubectl. In dontAsk mode
# every part of a compound command must match a rule, so without these an
# opening `ls; kubectl ...` check is denied outright. printenv is pinned to
# KUBECONFIG: the agent environment keeps provider credentials.
ALLOWED_TOOLS = ("Bash(kubectl *)", "Bash(python3 *)", "Bash(cd *)",
                 # Redirections (`echo x > f`) are still rejected by dontAsk under these
                 # prefix rules. `tail` needs no rule: Claude Code already treats it as
                 # read-only (observed in 2.1.296).
                 "Bash(echo *)", "Bash(ls *)", "Bash(pwd)", "Bash(head *)",
                 "Bash(printenv KUBECONFIG)", "Read", "Grep", "Glob")
# Claude Code denies any command that expands a shell variable (e.g. $KUBECONFIG)
# in dontAsk mode regardless of the allow list. Agents that hit that denial
# first often conclude the shell is unavailable and stop, so say so up front.
# Applied identically to both arms; it says nothing about Kerberator.
SHELL_NOTE = ("Shell commands run under a fixed allow list. Commands that expand shell "
              "variables (for example $KUBECONFIG) are always denied; use `printenv KUBECONFIG` "
              "instead. KUBECONFIG is already set for this session, so kubectl uses it by default. If a command is denied, retry with a simpler command: a denial "
              "does not mean the shell is unavailable.")
DENIED_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit", "WebFetch", "WebSearch", "Task", "Agent")

# Claude Code tool name -> name understood by agents.base.tool_kind
_TOOL_NAMES = {"bash": "shell", "read": "read", "grep": "grep", "glob": "glob", "ls": "ls",
               "write": "write", "edit": "edit", "multiedit": "multiedit",
               "notebookedit": "notebookedit", "skill": "skill", "todowrite": "todowrite",
               "task": "task", "agent": "task"}
_EXIT_CODE = re.compile(r"^\s*Exit code (\d+)", re.M)


def build_argv(request: Any, prompt: str, resume_session: str | None) -> list[str]:
    allowed = list(ALLOWED_TOOLS) + (["Skill"] if request.skill_access else [])
    denied = list(DENIED_TOOLS) + ([] if request.skill_access else ["Skill"])
    argv = [CLAUDE_BIN, "-p", "--output-format", "stream-json", "--verbose",
            "--permission-mode", "dontAsk", "--setting-sources", "project",
            "--strict-mcp-config",
            "--allowedTools", ",".join(allowed),
            "--disallowedTools", ",".join(denied),
            "--append-system-prompt", SHELL_NOTE]
    if not request.skill_access:
        argv.append("--disable-slash-commands")
    if request.model:
        argv += ["--model", request.model]
    if resume_session:
        argv += ["--resume", resume_session]
    return argv + ["--", prompt]


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict))
    return "" if content is None else json.dumps(content)


def parse(stdout: str) -> common.ParsedPhase:
    out = common.ParsedPhase()
    order: list[tuple[str, dict]] = []      # ("call"|"result"|"text", payload) in stream order
    denied: set[str] = set()
    results: set[str] = set()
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
        kind, sub = record.get("type"), record.get("subtype")
        if kind == "system" and sub == "init":
            out.session_id = record.get("session_id") or out.session_id
            out.model = record.get("model") or out.model
            out.cli_version = record.get("claude_code_version") or out.cli_version
        elif kind == "system" and sub == "permission_denied":
            if record.get("tool_use_id"):
                denied.add(record["tool_use_id"])
        elif kind in ("assistant", "user"):
            message = record.get("message") or {}
            content = message.get("content")
            if isinstance(content, str):
                content = [{"type": "text", "text": content}] if kind == "assistant" else []
            for block in content or []:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if kind == "assistant" and btype == "text" and block.get("text"):
                    order.append(("text", {"text": block["text"], "ts": record.get("timestamp")}))
                elif kind == "assistant" and btype == "tool_use":
                    order.append(("call", {**block, "ts": record.get("timestamp")}))
                elif kind == "user" and btype == "tool_result":
                    results.add(block.get("tool_use_id"))
                    order.append(("result", {**block, "ts": record.get("timestamp")}))
        elif kind == "result":
            out.finished = True
            out.is_error = bool(record.get("is_error")) or sub not in (None, "success")
            if isinstance(record.get("result"), str):
                out.final_text = record["result"]
            out.session_id = record.get("session_id") or out.session_id
            usage = dict(record.get("usage") or {})
            if isinstance(record.get("total_cost_usd"), (int, float)):
                usage["total_cost_usd"] = record["total_cost_usd"]
            if isinstance(record.get("num_turns"), int):
                usage["num_turns"] = record["num_turns"]
            out.usage = {k: v for k, v in usage.items() if isinstance(v, (int, float, str))}
            for d in record.get("permission_denials") or []:
                if isinstance(d, dict) and d.get("tool_use_id"):
                    denied.add(d["tool_use_id"])

    commands: dict[str, str | None] = {}
    for what, item in order:
        if what == "text":
            out.events.append({"type": "agent_message", "text": item["text"], "timestamp": item["ts"]})
        elif what == "call":
            call_id = item.get("id")
            name = str(item.get("name") or "")
            tool = _TOOL_NAMES.get(name.lower(), name.lower() or None)
            args = item.get("input") if isinstance(item.get("input"), dict) else {}
            command = args.get("command") if tool == "shell" else None
            commands[call_id] = command
            if call_id in denied:
                executed = False
            elif call_id in results:
                executed = True
            else:
                executed = None
            detail = None if tool == "shell" else common.clip(json.dumps(args, sort_keys=True), 500)
            out.events.append({"type": "tool_call", "tool": tool, "command": command, "text": detail,
                               "executed": executed, "call_id": call_id, "timestamp": item["ts"]})
        elif what == "result":
            call_id = item.get("tool_use_id")
            if call_id in denied:
                continue        # denial notice, not tool output
            body = _content_text(item.get("content"))
            is_error = bool(item.get("is_error"))
            match = _EXIT_CODE.search(body)
            exit_code = int(match.group(1)) if match else (1 if is_error else 0)
            out.events.append({"type": "tool_result", "call_id": call_id,
                               "command": commands.get(call_id), "exit_code": exit_code,
                               "stdout": None if is_error else common.clip(body),
                               "stderr": common.clip(body) if is_error else None,
                               "timestamp": item["ts"]})
    if out.final_text is None:
        texts = [e["text"] for e in out.events if e["type"] == "agent_message"]
        out.final_text = texts[-1] if texts else None
    return out


def run_agent(request: Any, approval_callback: Callable[[ApprovalRequest], ApprovalDecision],
              *, runner: common.Runner | None = None) -> AgentRun:
    return common.execute(PROVIDER, request, approval_callback,
                          build_argv=build_argv, parse=parse, runner=runner,
                          # a resumed session reports total_cost_usd for the whole session so far,
                          # while its token counts cover only that call
                          cumulative_usage_keys=frozenset({"total_cost_usd"}))
