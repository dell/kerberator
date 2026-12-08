"""Tests for the Claude-backed LLM judge (no real model is called)."""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents.base import AgentRun  # noqa: E402
from grading import llm_judge, llm_judge_claude  # noqa: E402
from grading.results import CheckResult, Finding  # noqa: E402


def stream(*records):
    return "\n".join(json.dumps(r) for r in records) + "\n"


INIT = {"type": "system", "subtype": "init", "model": "claude-sonnet-5-5", "session_id": "s"}
RESULT = {"type": "result", "subtype": "success", "is_error": False, "result": '{"ok": true}',
          "session_id": "s"}


class CallClaudeTests(unittest.TestCase):
    def call(self, stdout, returncode=0, raises=None):
        seen = {}

        def run(argv, **kwargs):
            seen.update(argv=argv, **kwargs)
            if raises:
                raise raises
            return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr="")

        return llm_judge_claude.call_claude("judge this", "claude-sonnet-5-5", run=run), seen

    def test_runs_with_no_tools_settings_or_cluster_access(self):
        (text, model), seen = self.call(stream(INIT, RESULT))
        self.assertEqual((text, model), ('{"ok": true}', "claude-sonnet-5-5"))
        argv = seen["argv"]
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "")
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("--disable-slash-commands", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "claude-sonnet-5-5")
        self.assertEqual(argv[argv.index("--system-prompt") + 1], llm_judge_claude.SYSTEM_PROMPT)
        self.assertNotIn("judge this", argv)  # prompt goes on stdin
        self.assertEqual(seen["input"], "judge this")
        self.assertEqual(seen["env"]["KUBECONFIG"], os.devnull)

    def test_environment_keeps_only_login_and_auth_variables(self):
        with patch.dict("os.environ", {"HOME": "/h", "USER": "u", "CLAUDE_CONFIG_DIR": "/c",
                                       "AWS_DEFAULT_REGION": "us-east-1", "KUBECONFIG": "/admin",
                                       "ANTHROPIC_MODEL": "m", "GH_TOKEN": "x",
                                       "SECRET_THING": "y"}, clear=True):
            _, seen = self.call(stream(INIT, RESULT))
        self.assertEqual(seen["env"], {"HOME": "/h", "USER": "u", "CLAUDE_CONFIG_DIR": "/c",
                                       "AWS_DEFAULT_REGION": "us-east-1", "KUBECONFIG": os.devnull})

    def test_failures_raise_judge_error(self):
        error = dict(RESULT, is_error=True, result="Not logged in")
        tool = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]}}
        for kwargs in ({"stdout": stream(INIT, error)},
                       {"stdout": stream(INIT, RESULT), "returncode": 1},
                       {"stdout": stream(INIT)},
                       {"stdout": "not json\n"},
                       {"stdout": stream(INIT, tool, RESULT)},
                       {"stdout": "", "raises": subprocess.TimeoutExpired("claude", 1)},
                       {"stdout": "", "raises": FileNotFoundError("claude")}):
            with self.subTest(**{k: str(v)[:60] for k, v in kwargs.items()}):
                with self.assertRaises(llm_judge.JudgeError):
                    self.call(**kwargs)


class ClaudeJudgeCaseTests(unittest.TestCase):
    def agent(self, model="claude-opus-5-5"):
        return AgentRun(provider="claude", arm="skill", status="completed", model=model,
                        trace_completeness="complete", final_response="Kerberator is healthy.")

    def test_requires_explicit_judge_model_different_from_agent(self):
        for model in (None, "", "claude-opus-5-5", "Claude-Opus-5-5 "):
            with self.subTest(model=model), \
                    patch.object(llm_judge_claude, "call_claude") as mock_claude:
                with self.assertRaises(llm_judge.JudgeError):
                    llm_judge_claude.judge_case({"case_id": "c"}, {"case_id": "c"}, self.agent(),
                                                None, model=model)
                mock_claude.assert_not_called()

    def test_declares_provider_for_failed_runs(self):
        self.assertEqual(llm_judge_claude.JUDGE_PROVIDER, "claude")
        self.assertEqual(llm_judge.JUDGE_PROVIDER, "copilot")

    def test_full_pipeline_reports_claude_provider(self):
        template = {"case_id": "dg02-01-healthy",
                    "must_report": {"Identify the correct diagnosis": None},
                    "must_not_report": {}, "general": {}}
        response = json.dumps({"case_id": "dg02-01-healthy", "judgments": [{
            "category": "must_report", "criterion": "Identify the correct diagnosis",
            "verdict": "PASS", "reason": "The answer identifies the diagnosis.",
            "evidence_refs": ["agent_response"]}]})
        agent = self.agent()
        system = CheckResult.from_findings([Finding(rule_id="system.fixture", status="PASS",
                                                    reason="Expected fixture observed")])
        with patch.object(llm_judge_claude, "call_claude",
                          return_value=(response, "claude-sonnet-5-5")) as mock_claude, \
                patch.object(llm_judge, "call_copilot") as mock_copilot:
            result = llm_judge_claude.judge_case(
                {"case_id": "dg02-01-healthy", "prompt": "Diagnose", "expected": {}},
                template, agent, system, model="claude-sonnet-5-5")
        mock_copilot.assert_not_called()
        self.assertEqual(mock_claude.call_args.kwargs["model"], "claude-sonnet-5-5")
        self.assertEqual((result["judge_provider"], result["judge_model"]),
                         ("claude", "claude-sonnet-5-5"))
        self.assertEqual(result["judgments"][0]["verdict"], "PASS")


if __name__ == "__main__":
    unittest.main()
