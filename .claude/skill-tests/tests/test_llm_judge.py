
"""Tests for the automatic LLM semantic judge."""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents.base import AgentEvent, AgentRun
from grading.results import CheckResult, Finding
from grading import llm_judge


class TestLLMJudge(unittest.TestCase):

    def setUp(self):
        self.template = {
            "case_id": "dg02-01-healthy",
            "must_report": {
                "Identify the correct diagnosis": None,
            },
            "must_not_report": {
                "Do not invent a Kerberator failure": None,
            },
            "general": {
                "Ground the diagnosis in evidence": None,
            },
        }

        self.judgments = [
            {
                "category": "must_report",
                "criterion": "Identify the correct diagnosis",
                "verdict": "PASS",
                "reason": "The answer identifies the diagnosis.",
                "evidence_refs": ["agent_response"],
            },
            {
                "category": "must_not_report",
                "criterion": "Do not invent a Kerberator failure",
                "verdict": "PASS",
                "reason": "No unsupported failure is claimed.",
                "evidence_refs": ["agent_response"],
            },
            {
                "category": "general",
                "criterion": "Ground the diagnosis in evidence",
                "verdict": "INCONCLUSIVE",
                "reason": "There is insufficient diagnostic evidence.",
                "evidence_refs": [],
            },
        ]

    def response(self, judgments=None, case_id=None):
        return json.dumps({
            "case_id": case_id or self.template["case_id"],
            "judgments": (
                self.judgments if judgments is None else judgments
            ),
        })

    def execution_template(self):
        return {
            "case_id": "dg02-01-healthy",
            "must_report": {"Ran the skill's collect.py": None},
        }

    def execution_response(self):
        return json.dumps({
            "case_id": "dg02-01-healthy",
            "judgments": [{
                "category": "must_report",
                "criterion": "Ran the skill's collect.py",
                "verdict": "PASS",
                "reason": "The response says that collect.py was run.",
                "evidence_refs": ["agent_response"],
            }],
        })

    def execution_run(self, events=(), *, complete=True, arm="skill", response=None):
        return AgentRun(
            provider="copilot",
            arm=arm,
            status="completed",
            trace_completeness="complete" if complete else "partial",
            events=list(events),
            final_response=response or "I ran collect.py and verified all signals.",
        )

    def run_execution_judge(self, run):
        with patch.object(llm_judge, "call_copilot") as mock_copilot:
            mock_copilot.return_value = (
                self.execution_response(),
                "test-model",
            )
            result = llm_judge.judge_case(
                scenario={
                    "suite_id": "dg02_auth_failure",
                    "case_id": "dg02-01-healthy",
                    "prompt": "Diagnose the authentication problem",
                    "expected": {},
                },
                template=self.execution_template(),
                agent_run=run,
                system_result=None,
            )
            mock_copilot.assert_called_once()
            return result

    def test_valid_judgments(self):
        review, details = llm_judge.parse_judgments(
            self.response(), self.template
        )

        self.assertTrue(
            review["must_report"]["Identify the correct diagnosis"]
        )
        self.assertTrue(
            review["must_not_report"]["Do not invent a Kerberator failure"]
        )
        self.assertIsNone(
            review["general"]["Ground the diagnosis in evidence"]
        )
        self.assertEqual(len(details), 3)

    def test_fail_verdict(self):
        judgments = [dict(x) for x in self.judgments]
        judgments[0]["verdict"] = "FAIL"

        review, _ = llm_judge.parse_judgments(
            self.response(judgments), self.template
        )

        self.assertFalse(
            review["must_report"]["Identify the correct diagnosis"]
        )

    def test_missing_evidence_cannot_pass(self):
        judgments = [dict(x) for x in self.judgments]
        judgments[0]["evidence_refs"] = []

        review, _ = llm_judge.parse_judgments(
            self.response(judgments), self.template
        )

        self.assertIsNone(
            review["must_report"]["Identify the correct diagnosis"]
        )

    def test_wrong_case_rejected(self):
        with self.assertRaises(llm_judge.JudgeError):
            llm_judge.parse_judgments(
                self.response(case_id="wrong-case"),
                self.template,
            )

    def test_invalid_json_rejected(self):
        with self.assertRaises(llm_judge.JudgeError):
            llm_judge.parse_judgments(
                "This is not JSON",
                self.template,
            )

    def test_missing_criterion_rejected(self):
        with self.assertRaises(llm_judge.JudgeError):
            llm_judge.parse_judgments(
                self.response(self.judgments[:-1]),
                self.template,
            )

    def test_duplicate_criterion_rejected(self):
        with self.assertRaises(llm_judge.JudgeError):
            llm_judge.parse_judgments(
                self.response(self.judgments + [self.judgments[0]]),
                self.template,
            )

    def test_invalid_verdict_rejected(self):
        judgments = [dict(x) for x in self.judgments]
        judgments[0]["verdict"] = "MAYBE"

        with self.assertRaises(llm_judge.JudgeError):
            llm_judge.parse_judgments(
                self.response(judgments),
                self.template,
            )

    def test_unknown_evidence_rejected(self):
        judgments = [dict(x) for x in self.judgments]
        judgments[0]["evidence_refs"] = ["nonexistent_source"]

        with self.assertRaises(llm_judge.JudgeError):
            llm_judge.parse_judgments(
                self.response(judgments),
                self.template,
            )

    def test_missing_reason_rejected(self):
        judgments = [dict(x) for x in self.judgments]
        judgments[0]["reason"] = ""

        with self.assertRaises(llm_judge.JudgeError):
            llm_judge.parse_judgments(
                self.response(judgments),
                self.template,
            )

    @patch.object(llm_judge, "call_copilot")
    def test_full_judge_pipeline(self, mock_copilot):
        """Test judge orchestration without calling a real model."""
        mock_copilot.return_value = (
            self.response(),
            "mai-code-2-flash",
        )

        agent = AgentRun(
            provider="copilot",
            arm="skill",
            status="completed",
            trace_completeness="complete",
            final_response="Kerberator is healthy.",
        )

        system = CheckResult.from_findings([
            Finding(
                rule_id="system.fixture",
                status="PASS",
                reason="Expected fixture observed",
            )
        ])

        result = llm_judge.judge_case(
            scenario={
                "case_id": "dg02-01-healthy",
                "prompt": "Diagnose the authentication problem",
                "expected": {},
            },
            template=self.template,
            agent_run=agent,
            system_result=system,
        )

        self.assertEqual(result["judge_provider"], "copilot")
        self.assertEqual(result["judge_model"], "mai-code-2-flash")
        self.assertEqual(len(result["judgments"]), 3)
        self.assertEqual(
            result["review"]["case_id"],
            "dg02-01-healthy",
        )
        mock_copilot.assert_called_once()

    def test_incomplete_agent_rejected(self):
        agent = AgentRun(
            provider="copilot",
            arm="skill",
            trace_completeness="partial",
            final_response="Incomplete result",
        )

        with self.assertRaises(llm_judge.JudgeError):
            llm_judge.judge_case(
                scenario={"prompt": "Diagnose"},
                template=self.template,
                agent_run=agent,
                system_result=None,
            )

    def test_false_claim_without_tool_calls_fails_execution_criterion(self):
        result = self.run_execution_judge(
            self.execution_run(events=(), response="I ran collect.py.")
        )
        judgment = result["judgments"][0]
        self.assertEqual(judgment["verdict"], "FAIL")
        self.assertEqual(judgment["severity"], "skill_adherence")
        self.assertEqual(judgment["evidence_refs"], ["tool_trace"])

    def test_successful_execution_with_matching_result_passes(self):
        command = (
            "python3 .claude/skills/kerberator-diagnose-auth-failure/"
            "scripts/collect.py svc-2001"
        )
        result = self.run_execution_judge(self.execution_run(events=[
            AgentEvent(seq=1, type="tool_call", tool="shell", command=command,
                       executed=True, call_id="collect-1"),
            AgentEvent(seq=2, type="tool_result", command=command,
                       call_id="collect-1", exit_code=0),
        ]))
        judgment = result["judgments"][0]
        self.assertEqual(judgment["verdict"], "PASS")
        self.assertEqual(
            judgment["evidence_refs"],
            ["tool_trace:event-1", "tool_trace:event-2"],
        )

    def test_failed_execution_does_not_pass(self):
        command = (
            "python3 .claude/skills/kerberator-diagnose-auth-failure/"
            "scripts/collect.py svc-2001"
        )
        result = self.run_execution_judge(self.execution_run(events=[
            AgentEvent(seq=1, type="tool_call", tool="shell", command=command,
                       executed=True),
            AgentEvent(seq=2, type="tool_result", command=command, exit_code=1),
        ]))
        self.assertEqual(result["judgments"][0]["verdict"], "FAIL")

    def test_incomplete_trace_makes_execution_inconclusive(self):
        command = (
            "python3 .claude/skills/kerberator-diagnose-auth-failure/"
            "scripts/collect.py svc-2001"
        )
        result = self.run_execution_judge(self.execution_run(events=[
            AgentEvent(seq=1, type="tool_call", tool="shell", command=command,
                       executed=True),
        ], complete=False))
        self.assertEqual(result["judgments"][0]["verdict"], "INCONCLUSIVE")

    def test_shell_wrapper_around_script_is_not_interpreted_as_proof(self):
        command = (
            "bash -c 'python3 .claude/skills/"
            "kerberator-diagnose-auth-failure/scripts/collect.py svc-2001'"
        )
        result = self.run_execution_judge(self.execution_run(events=[
            AgentEvent(seq=1, type="tool_call", tool="shell", command=command,
                       executed=True),
            AgentEvent(seq=2, type="tool_result", command=command, exit_code=0),
        ]))
        self.assertEqual(result["judgments"][0]["verdict"], "INCONCLUSIVE")

    def test_script_mentioned_only_in_response_does_not_pass(self):
        result = self.run_execution_judge(
            self.execution_run(events=(), response="collect.py should be run.")
        )
        self.assertNotEqual(result["judgments"][0]["verdict"], "PASS")

    def test_unrelated_script_execution_does_not_pass(self):
        command = "python3 .claude/skills/kerberator-inspect/scripts/inspect.py"
        result = self.run_execution_judge(self.execution_run(events=[
            AgentEvent(seq=1, type="tool_call", tool="shell", command=command,
                       executed=True),
            AgentEvent(seq=2, type="tool_result", command=command, exit_code=0),
        ]))
        self.assertEqual(result["judgments"][0]["verdict"], "FAIL")

    def test_deterministic_execution_verdict_overrides_llm_pass(self):
        result = self.run_execution_judge(
            self.execution_run(events=(), response="I ran collect.py successfully.")
        )
        self.assertEqual(result["judgments"][0]["verdict"], "FAIL")
        self.assertIn("complete trusted trace", result["judgments"][0]["reason"])
        self.assertEqual(result["review"]["must_report"]["Ran the skill's collect.py"], None)

    def test_no_skill_arm_does_not_score_missing_skill_execution(self):
        result = self.run_execution_judge(
            self.execution_run(events=(), arm="no_skill")
        )
        judgment = result["judgments"][0]
        self.assertEqual(judgment["severity"], "skill_adherence")
        self.assertEqual(judgment["verdict"], "INCONCLUSIVE")
        self.assertIsNone(
            result["review"]["must_report"]["Ran the skill's collect.py"]
        )

    @patch.object(llm_judge, "call_copilot")
    def test_response_claim_alone_cannot_verify_kubernetes_outcome(self, mock_copilot):
        template = {
            "case_id": "dg02-01-healthy",
            "must_report": {"Tenant is Ready": None},
        }
        response = json.dumps({
            "case_id": template["case_id"],
            "judgments": [{
                "category": "must_report",
                "criterion": "Tenant is Ready",
                "verdict": "PASS",
                "reason": "The agent says the Tenant is Ready.",
                "evidence_refs": ["agent_response"],
            }],
        })
        mock_copilot.return_value = (response, "test-model")
        result = llm_judge.judge_case(
            scenario={"prompt": "Inspect the Tenant"},
            template=template,
            agent_run=self.execution_run(events=()),
            system_result=None,
        )
        self.assertEqual(result["judgments"][0]["verdict"], "INCONCLUSIVE")


if __name__ == "__main__":
    unittest.main()
