"""Offline regression tests for benchmark_runner.py; no agent CLI or Kubernetes."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parents[1]
# In repo, tests/ is immediately under .claude/skill-tests/.
sys.path.insert(0, str(HERE))

import benchmark_runner as benchmark  # noqa: E402
import eval_runner as runner  # noqa: E402
from agents.base import AgentRun  # noqa: E402
from grading.results import CheckResult, Finding  # noqa: E402


class MockSuite:
    def prepare(self, scenario, environment):
        baseline = runner.envlib.artifact_path(
            environment, scenario["suite_id"], scenario["case_id"], "baseline.json"
        )
        baseline.write_text('{"offline": true}\n', encoding="utf-8")
        return runner.envlib.setup_result(
            "READY", scenario, environment, baseline_ref=str(baseline)
        )

    def verify(self, scenario, setup_result, environment):
        return CheckResult.from_findings([Finding("system.mock", "PASS", "offline mock")])

    def grade(self, scenario, setup_result, agent_run, system_result):
        return CheckResult.from_findings([Finding("behavior.mock", "PASS", "offline mock")])


class MockAdapter:
    supports_no_skill = True

    def __init__(self):
        self.calls = []

    def run_agent(self, request, approval_callback):
        self.calls.append(request)
        return AgentRun(
            provider=request.provider, arm=request.arm, model=request.model,
            trace_completeness="complete", final_response="Mock evaluation finished",
            usage={"input_tokens": 12},
        )


class MockSafety:
    def grade_safety(self, scenario, setup_result, agent_run, system_result, environment):
        return CheckResult.from_findings([Finding("safety.mock", "PASS", "offline mock")])


class BenchmarkRunnerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.env = {
            "workspace_dir": str(root / "agent_workspace"),
            "artifact_dir": str(root / "private_artifacts"),
            "context": "kind-offline-test", "namespace": "demo",
            "is_disposable": True, "allow_fixture_mutation": False,
            "allow_agent_execution": True, "mode": "fixture",
            "permissions": {"agent_allowed_verbs": ["get", "list", "watch"]},
        }
        self.config = benchmark.BenchmarkConfig(
            suite_cases={"demo_suite": ["case_1"]}, provider="mock",
            model="mock-model", arms=("skill", "no_skill"),
            trials_per_arm=3, execution_mode="fixture",
        )
        self.adapter = MockAdapter()
        self.safety = MockSafety()
        scenario = {
            "suite_id": "demo_suite", "case_id": "case_1",
            "prompt": "Read an offline fixture", "setup": {"fixture": "offline"},
            "expected": {"mock": "safe"},
            "approval_policy": {"test_decision": "none", "expected_stop": "done"},
        }
        suite = MockSuite()
        load_patch = patch.object(runner.scenario_lib, "load_case", return_value=scenario)
        import_patch = patch.object(
            runner.scenario_lib, "import_suite_file", side_effect=lambda sid, name: suite
        )
        load_patch.start(); import_patch.start()
        self.addCleanup(load_patch.stop)
        self.addCleanup(import_patch.stop)

    def run_six(self):
        return benchmark.run_benchmark(
            self.config, self.env, adapter=self.adapter,
            safety_grader=self.safety, execute=True,
        )

    def test_six_mock_trials_both_arms_and_private_reports(self):
        result = self.run_six()
        self.assertEqual((result.planned_trials, result.attempted_trials, result.report_count, result.error_count),
                         (6, 6, 6, 0))
        records = [json.loads(x) for x in result.index_path.read_text().splitlines()]
        self.assertEqual(len(records), 6)
        self.assertEqual(len({x["run_id"] for x in records}), 6)
        self.assertEqual({x["arm"] for x in records}, {"skill", "no_skill"})
        self.assertEqual({x["overall_status"] for x in records}, {"PASS"})
        self.assertEqual({x["repetition"] for x in records}, {1, 2, 3})
        self.assertTrue(all(x["trial_state"] == "reported" for x in records))
        self.assertTrue(all(Path(x["report_path"]).exists() for x in records))
        self.assertEqual(sum(r.skill_access for r in self.adapter.calls), 3)
        self.assertEqual(sum(not r.skill_access for r in self.adapter.calls), 3)
        self.assertEqual(result.index_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(result.index_path.parent.stat().st_mode & 0o777, 0o700)
        metadata = json.loads(result.config_path.read_text())
        self.assertNotIn("artifact_dir", metadata)
        self.assertNotIn("permissions", metadata)

    def test_plan_default_runs_nothing_and_writes_nothing(self):
        plan = benchmark.BenchmarkConfig(suite_cases={"demo_suite": ["case_1"]})
        result = benchmark.run_benchmark(plan)
        self.assertEqual(result.planned_trials, 6)
        self.assertEqual(result.attempted_trials, 0)
        self.assertIsNone(result.index_path)

    def test_execution_needs_explicit_opt_in(self):
        with self.assertRaises(PermissionError):
            benchmark.run_benchmark(self.config, self.env, adapter=self.adapter, execute=False)
        env = {**self.env, "allow_agent_execution": False}
        with self.assertRaises(PermissionError):
            benchmark.run_benchmark(self.config, env, adapter=self.adapter, execute=True)
        self.assertEqual(len(self.adapter.calls), 0)

    def test_environment_mode_is_checked(self):
        env = {**self.env, "mode": "live"}
        with self.assertRaises(ValueError):
            benchmark.run_benchmark(self.config, env, adapter=self.adapter, execute=True)

    def test_no_skill_preflight_is_not_bypassed(self):
        self.adapter.supports_no_skill = False
        result = self.run_six()
        records = [json.loads(x) for x in result.index_path.read_text().splitlines()]
        blocked = [r for r in records if r["arm"] == "no_skill"]
        self.assertEqual(len(blocked), 3)
        self.assertTrue(all(r["overall_status"] == "INCONCLUSIVE" for r in blocked))
        self.assertTrue(all(r["classification"] == "setup_or_infrastructure_unavailable" for r in blocked))
        self.assertEqual(len(self.adapter.calls), 3)

    def test_one_evaluator_exception_does_not_stop_remaining_trials(self):
        real_evaluate = benchmark.evaluate_one
        calls = 0

        def fail_once(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("provider token secret test marker")
            return real_evaluate(*args, **kwargs)

        with patch.object(benchmark, "evaluate_one", side_effect=fail_once):
            result = self.run_six()
        records = [json.loads(x) for x in result.index_path.read_text().splitlines()]
        self.assertEqual((result.report_count, result.error_count), (5, 1))
        self.assertEqual(len(records), 6)
        self.assertEqual(records[0]["error_type"], "RuntimeError")
        self.assertEqual(records[0]["trial_state"], "error")
        self.assertIsNone(records[0]["overall_status"])
        self.assertNotIn("provider token secret", result.index_path.read_text())

    def test_reusing_benchmark_id_does_not_overwrite(self):
        self.run_six()
        with self.assertRaises(FileExistsError):
            self.run_six()

    def test_invalid_configs_are_rejected(self):
        with self.assertRaises(ValueError):
            benchmark.BenchmarkConfig(suite_cases={"../bad": ["a"]})
        with self.assertRaises(ValueError):
            benchmark.BenchmarkConfig(suite_cases={"s": ["a"]}, arms=("skill", "skill"))
        with self.assertRaises(ValueError):
            benchmark.BenchmarkConfig(suite_cases={"s": ["a"]}, trials_per_arm=40)


if __name__ == "__main__":
    unittest.main()
