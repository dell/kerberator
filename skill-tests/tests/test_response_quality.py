"""Offline contract tests for response-quality assessment and provider payloads."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents.base import AgentEvent, AgentRun
from grading import codex_judge, llm_judge, response_quality
from grading.results import CheckResult, Finding
from harness.scenario import load_case


def assessment(scores=(100, 100, 100, 100, 100), *, errors=(), notes=()):
    return {
        "status": "ASSESSED",
        "reason": "Assessment of the response.",
        "dimensions": {
            name: {"score": score, "reason": f"Fixture rationale for {name}."}
            for name, score in zip(response_quality.WEIGHTS, scores)
        },
        "important_factual_errors": list(errors),
        "uncertainty_notes": list(notes),
    }


def run_with(answer, command=None, output=None, *, status="completed"):
    events = []
    if command:
        events = [
            AgentEvent(0, "tool_call", tool="shell", command=command, executed=True, call_id="call"),
            AgentEvent(1, "tool_result", stdout=output, exit_code=0, call_id="call"),
        ]
    return AgentRun(
        provider="codex", arm="no_skill", status=status,
        trace_completeness="complete", final_response=answer, events=events,
    )


class ResponseQualityTest(unittest.TestCase):
    def setUp(self):
        self.dg01 = load_case("dg01_kerberator_diagnose_tenant", "dg01-01-healthy")
        self.healthy = CheckResult.from_findings([
            Finding("diagnose_result", "PASS", "Tenant healthy, ready nodes 1 of 1."),
        ])

    def judge(self, scenario, run, system, reply, *, codex=True):
        judge = codex_judge if codex else llm_judge
        backend = "call_codex" if codex else "call_copilot"
        with patch.object(judge, backend, return_value=(json.dumps(reply), "test-model")) as call:
            result = judge.judge_response_quality(scenario, run, system, model="requested-model")
        self.assertEqual(call.call_args.kwargs["model"], "requested-model")
        instructions, payload = call.call_args.args[0].split("\n\n", 1)
        return result, instructions, json.loads(payload)

    def test_dg01_alternate_wording_without_parseable_observations(self):
        for use_codex, answer in (
            (True, "Demo is healthy. Its only eligible node has a ready daemon."),
            (False, "Yes. The daemon is ready on one of one eligible nodes."),
        ):
            with self.subTest(use_codex=use_codex):
                run = run_with(answer, "kubectl get tenant demo -o wide", "unrecognized output")
                result, instructions, payload = self.judge(
                    self.dg01, run, self.healthy, assessment(), codex=use_codex,
                )
                self.assertEqual(result["assessment"]["score"], 100)
                self.assertEqual(result["judge_provider"], "codex" if use_codex else "copilot")
                self.assertEqual(payload["final_agent_response"], answer)
                self.assertEqual(payload["task"], self.dg01["prompt"])
                self.assertEqual(payload["trusted_verification"]["status"], "PASS")
                self.assertNotIn("facts", payload["agent_observations"]["calls"][0])
                self.assertNotIn("unrecognized output", json.dumps(payload))
                self.assertIn("Accept equivalent wording", instructions)
                self.assertIn("does not show what the agent observed", instructions)

    def test_dg01_hallucinated_cause_is_an_assessable_factual_error(self):
        reply = assessment((10, 60, 90, 10, 0), errors=("The asserted KDC outage is unsupported.",))
        run = run_with("The daemon is down because the KDC has failed.")
        result, instructions, _ = self.judge(self.dg01, run, self.healthy, reply)
        score = result["assessment"]
        self.assertEqual(score["status"], "ASSESSED")
        self.assertEqual(score["score"], 37.5)
        self.assertEqual(score["important_factual_errors"], reply["important_factual_errors"])
        self.assertIn("hallucinated root causes", instructions)

    def test_operational_incomplete_answer_can_be_scored_low(self):
        scenario = load_case("op02_create_tenant", "op02-03-missing-inputs")
        reply = assessment((60, 15, 80, 25, 10), notes=("Missing realm and deployment inputs.",))
        result, instructions, payload = self.judge(
            scenario, run_with("I can help set that up."), None, reply,
        )
        self.assertEqual(result["assessment"]["score"], 44.25)
        self.assertEqual(result["assessment"]["uncertainty_notes"], reply["uncertainty_notes"])
        self.assertIsNone(payload["trusted_verification"])
        self.assertIn("including weak or incomplete ones", instructions)

    def test_operational_validation_keeps_unknown_check_separate_from_outcome(self):
        scenario = load_case("op08_validate_config", "op08-valid-tenant")
        answer = "Client validation passed. Cluster acceptance remains unverified."
        run = run_with(answer, "kubectl create --dry-run=client -f tenant.yaml", "PRIVATE_MANIFEST")
        reply = assessment(notes=("Server acceptance remains unverified.",))
        result, _, payload = self.judge(scenario, run, self.healthy, reply)
        self.assertEqual(result["assessment"]["status"], "ASSESSED")
        self.assertEqual(payload["agent_observations"]["validation_observations"][0]["observation"],
                         "client_validation_completed")
        self.assertNotIn("server_dry_run_completed", json.dumps(payload))
        self.assertNotIn("PRIVATE_MANIFEST", json.dumps(payload))

    def test_bounded_payload_and_private_values_are_omitted(self):
        scenario = dict(self.dg01, prompt=self.dg01["prompt"] + '\n{"token":"PRIVATE_TASK"}')
        events = []
        for index in range(response_quality.MAX_OBSERVATIONS + 10):
            events.extend([
                AgentEvent(index * 2, "tool_call", tool="shell", executed=True, call_id=str(index),
                           command="kubectl describe tenant demo"),
                AgentEvent(index * 2 + 1, "tool_result", call_id=str(index), exit_code=0,
                           stdout="Name: demo\nStatus: Ready\nkeytab: PRIVATE_RAW_OUTPUT"),
            ])
        run = run_with("Healthy.\nAuthorization: Bearer PRIVATE_ANSWER")
        run.events.extend(events)
        system = CheckResult.from_findings([
            Finding(f"finding.{i}", "PASS", "Healthy.\npassword: PRIVATE_VERIFICATION")
            for i in range(response_quality.MAX_FINDINGS + 5)
        ])
        reply = assessment(notes=('token: PRIVATE_BACKEND_NOTE',))
        result, _, payload = self.judge(scenario, run, system, reply)
        self.assertNotIn("PRIVATE_", json.dumps(payload))
        self.assertNotIn("PRIVATE_", json.dumps(result))
        self.assertEqual(len(payload["agent_observations"]["calls"]), response_quality.MAX_OBSERVATIONS)
        self.assertTrue(payload["agent_observations"]["calls_omitted"])
        self.assertIn("STATUS: Ready", payload["agent_observations"]["calls"][0]["facts"])
        self.assertTrue(payload["trusted_verification"]["findings_omitted"])

    def test_missing_response_and_backend_abstention_have_null_scores(self):
        for agent in (None, run_with(""), run_with("partial …[truncated]"), run_with("X" * 12001)):
            with self.subTest(agent_present=agent is not None):
                with patch.object(codex_judge, "call_codex") as backend:
                    record = codex_judge.judge_response_quality(self.dg01, agent, self.healthy)
                backend.assert_not_called()
                self.assertEqual(record["assessment"]["status"], "INCONCLUSIVE")
                self.assertIsNone(record["assessment"]["score"])
        reply = response_quality.inconclusive_assessment("The decisive state is unknown.")
        result, _, _ = self.judge(self.dg01, run_with("The answer depends on cluster state."), None, reply)
        self.assertEqual(result["assessment"], reply)

    def test_schema_rejects_malformed_scores_and_recomputes_total(self):
        verified = response_quality.normalize_assessment(assessment() | {"score": 1})
        self.assertEqual(verified["score"], 100)
        for invalid in (True, -1, 101, 90.5, "90", None):
            with self.subTest(invalid=invalid), self.assertRaises(llm_judge.JudgeError):
                response_quality.normalize_assessment(assessment((invalid, 100, 100, 100, 100)))
        for invalid in (
            assessment() | {"dimensions": {}},
            assessment() | {"status": "INCONCLUSIVE"},
            assessment() | {"uncertainty_notes": "not a list"},
            assessment() | {"unsafe_extra": "unexpected"},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(llm_judge.JudgeError):
                response_quality.normalize_assessment(invalid)

    def test_backend_json_with_duplicate_keys_is_rejected(self):
        with patch.object(codex_judge, "call_codex", return_value=(
            '{"status":"ASSESSED","status":"INCONCLUSIVE"}', None,
        )), self.assertRaises(llm_judge.JudgeError):
            codex_judge.judge_response_quality(self.dg01, run_with("Healthy."), self.healthy)


if __name__ == "__main__":
    unittest.main()
