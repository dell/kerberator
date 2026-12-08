"""LLM judge backed by the Claude Code CLI instead of Copilot.

Select it with `--judge-module grading.llm_judge_claude --judge-model
claude-sonnet-5-5`; `--judge-model` is required, and the runner rejects a
missing one, or the Claude agent's own model, before the agent runs. Prompt,
output validation and evidence grounding are shared with grading.llm_judge;
only the model call differs.

Caveat: when the agent under test is also Claude, the judge is not
independent of it. Prefer a different model than the agent, and do not compare
scores directly with runs judged by Copilot.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile

from agents.base import as_agent_run
from grading import llm_judge
from grading.llm_judge import JudgeError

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


_FAMILIES = ("fable", "opus", "sonnet", "haiku")
# Bedrock/Vertex spellings of the same model: "us.anthropic.claude-opus-5-5-v1:0",
# "global.anthropic.claude-opus-5-5-v1:0", Bedrock ARNs
# ("arn:aws:bedrock:...:inference-profile/us.anthropic.claude-..."),
# "claude-opus-5-5@20261001".
_ARN = re.compile(r"^arn:[^/]*/")
_PREFIX = re.compile(r"^(?:[a-z][a-z-]*\.)?anthropic[./]")
_SUFFIX = re.compile(r"(?:-v\d+:\d+|@[\w.-]+)$")
_DATED = re.compile(r"-\d{8}$")


def _model_key(name: str) -> str:
    key = name.strip().lower()
    key = re.sub(r"\[[^\]]*\]$", "", key)        # "opus[1m]" -> "opus"
    return _SUFFIX.sub("", _PREFIX.sub("", _ARN.sub("", key)))


def _family(key: str) -> str | None:
    return next((f for f in _FAMILIES
                 if re.search(rf"(?:^|[-._/]){f}(?:$|[-._/])", key)), None)


def same_model(a: str, b: str) -> bool:
    """True if two Claude model names may be the same model.

    Conservative on purpose: a bare family alias ("opus") counts as every
    model of that family, and a dated or platform ID counts as its base ID.
    """
    ka, kb = _model_key(a), _model_key(b)
    if _DATED.sub("", ka) == _DATED.sub("", kb):     # "claude-opus-5-5-20261001"
        return True
    fa, fb = _family(ka), _family(kb)
    return fa is not None and fa == fb and fa in (ka, kb)


def judge_config_issues(judge_model, *, agent_provider=None, agent_model=None) -> list[str]:
    """Checked by the runner before the agent runs, so a bad judge setting
    doesn't waste the trial. Also re-checked at judge time."""
    if not isinstance(judge_model, str) or not judge_model.strip():
        return ["the Claude judge requires an explicit --judge-model"]
    if _family(_model_key(judge_model)) is None:
        return [f"--judge-model {judge_model!r} must name a specific Claude model "
                "(for example claude-sonnet-5-5), not an alias like 'default'"]
    if agent_provider == "claude" and isinstance(agent_model, str) and agent_model.strip():
        if _family(_model_key(agent_model)) is None:
            # "default", "best", "opusplan": can't tell which model will run.
            return [f"agent --model {agent_model!r} does not name a specific Claude model, "
                    "so the judge can't be checked against it; pass e.g. claude-opus-5-5"]
        if same_model(judge_model, agent_model):
            return ["--judge-model must differ from the evaluated Claude agent's model "
                    f"({agent_model!r}); a model must not grade itself"]
    return []


def _backend(agent):
    """call_claude, plus a check that the model that actually answered is not
    the agent's own (catches aliases that resolved to the same model)."""
    claude_agent = agent is not None and agent.provider == "claude"
    agent_model = agent.model if claude_agent else None

    def call(prompt, model=None):
        if claude_agent and not agent_model:
            raise JudgeError("the Claude agent's model is unknown, so self-grading can't be ruled out")
        text, observed = call_claude(prompt, model=model)
        if claude_agent:
            if not observed:
                raise JudgeError("the judge's model is unknown, so self-grading can't be ruled out")
            if same_model(observed, agent_model):
                raise JudgeError("judge model resolved to the evaluated Claude agent's model")
        return text, observed
    return call


def _checked(agent_run, model):
    agent = as_agent_run(agent_run)
    issues = judge_config_issues(model, agent_provider=getattr(agent, "provider", None),
                                 agent_model=getattr(agent, "model", None))
    if issues:
        raise JudgeError(issues[0])
    return agent


def judge_case(scenario, template, agent_run, system_result, model: str | None = None):
    """Judge with Claude. The judge model must be explicit and, for a Claude
    agent, differ from the agent's own model (no self-grading)."""
    agent = _checked(agent_run, model)
    return llm_judge.judge_case(scenario, template, agent_run, system_result, model=model,
                                backend=_backend(agent), provider=JUDGE_PROVIDER)


def judge_response_quality(scenario, agent_run, system_result, model=None):
    """Claude-judged response-quality score, for the runner's
    `--judge-mode response_quality` (grading.response_quality and that flag
    come from the Codex judge PR, #82)."""
    try:
        from grading import response_quality
    except ImportError as exc:
        raise JudgeError("response-quality judging needs grading.response_quality "
                         "(not on this branch yet)") from exc

    agent = _checked(agent_run, model)
    return response_quality.judge_response_quality(
        scenario, agent_run, system_result, model,
        backend=_backend(agent), provider=JUDGE_PROVIDER,
    )
