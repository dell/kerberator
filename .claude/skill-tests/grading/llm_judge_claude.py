"""LLM judge backed by the Claude Code CLI instead of Copilot.

Select it with `--judge-module grading.llm_judge_claude` (and optionally
`--judge-model claude-sonnet-5-5`). Prompt, output validation and evidence
grounding are shared with grading.llm_judge; only the model call differs.

Caveat: when the agent under test is also Claude, the judge is not
independent of it. Prefer a different model than the agent, and do not compare
scores directly with runs judged by Copilot.
"""
from __future__ import annotations

import os
import subprocess
import tempfile

from agents.base import as_agent_run
from grading.llm_judge import JudgeError, judge_case as _judge_case

JUDGE_PROVIDER = "claude"
CLAUDE_BIN = os.environ.get("KERBERATOR_CLAUDE_BIN", "claude")

# Replaces Claude Code's default coding-agent system prompt, so verdicts depend
# only on the rubric in the user prompt.
SYSTEM_PROMPT = (
    "You are an evaluation judge. Follow the instructions in the user message "
    "exactly and reply with the requested JSON only. You have no tools."
)

# Claude Code finds its login via HOME and USER (macOS Keychain) or
# CLAUDE_CONFIG_DIR. Auth variables match the Claude agent adapter's
# (agents/adapter_common.agent_env), plus CA and proxy settings the CLI needs.
# Nothing else is inherited: no KUBECONFIG, no evaluator state, and not
# ANTHROPIC_MODEL (the judge model is always explicit).
_ENV_KEYS = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR",
    "XDG_CONFIG_HOME", "CLAUDE_CONFIG_DIR",
    "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE",
    "AWS_REGION", "AWS_DEFAULT_REGION", "AWS_ROLE_ARN", "AWS_WEB_IDENTITY_TOKEN_FILE",
    "ANTHROPIC_VERTEX_PROJECT_ID", "CLOUD_ML_REGION", "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_REGION",
})


def build_argv(model: str) -> list[str]:
    return [
        CLAUDE_BIN, "-p",
        "--output-format", "stream-json", "--verbose",
        "--model", model,
        "--system-prompt", SYSTEM_PROMPT,
        "--tools", "",                 # no built-in tools at all
        "--strict-mcp-config",         # and no MCP servers
        "--disable-slash-commands",    # and no skills
        "--setting-sources", "",       # no user/project/local settings or CLAUDE.md
        "--permission-mode", "dontAsk",
        "--no-session-persistence",
    ]


def call_claude(prompt: str, model: str, *, run=subprocess.run):
    """Run Claude as a judge with no tools. Returns (final text, observed model)."""
    from agents.claude import parse

    env = {key: value for key, value in os.environ.items() if key in _ENV_KEYS}
    env["KUBECONFIG"] = os.devnull
    with tempfile.TemporaryDirectory(prefix="kerberator-judge-") as workspace:
        try:
            # The prompt goes on stdin, not argv, so it can't be read from `ps`.
            result = run(build_argv(model), input=prompt, cwd=workspace, env=env,
                         capture_output=True, text=True, timeout=180, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise JudgeError(type(exc).__name__) from exc

    parsed = parse(result.stdout)
    if (result.returncode != 0 or parsed.is_error or not parsed.finished
            or parsed.issues or not parsed.final_text):
        raise JudgeError("Claude judge execution failed")
    # A judge is never authorized to execute tools.
    if any(event.get("type") == "tool_call" for event in parsed.events):
        raise JudgeError("Judge attempted tool execution")
    return parsed.final_text, parsed.model


def judge_case(scenario, template, agent_run, system_result, model: str | None = None):
    """Judge with Claude. The judge model must be explicit and, for a Claude
    agent, differ from the agent's own model (no self-grading)."""
    if not isinstance(model, str) or not model.strip():
        raise JudgeError("the Claude judge requires an explicit --judge-model")
    agent = as_agent_run(agent_run)
    if agent is not None and agent.provider == "claude" and agent.model and (
            agent.model.strip().lower() == model.strip().lower()):
        raise JudgeError("judge model must differ from the evaluated Claude agent's model")
    return _judge_case(scenario, template, agent_run, system_result, model=model,
                       call_model=call_claude, provider=JUDGE_PROVIDER)
