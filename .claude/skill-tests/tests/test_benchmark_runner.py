"""Offline regression tests for benchmark_runner.py; no agent CLI or Kubernetes."""
from __future__ import annotations

import json
import os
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
        self.assertEqual(result.index_path.parent.parent.stat().st_mode & 0o777, 0o700)
        completion_path = result.index_path.parent / "completion.json"
        self.assertEqual(completion_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(completion_path.read_text()), {
            "schema_version": "1.0",
            "benchmark_id": self.config.benchmark_id,
            "completion_state": "completed",
            "planned_trials": 6,
            "attempted_trials": 6,
            "report_count": 6,
            "error_count": 0,
        })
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
        completion = json.loads((result.index_path.parent / "completion.json").read_text())
        self.assertEqual(completion["completion_state"], "completed_with_errors")
        self.assertEqual((completion["planned_trials"], completion["attempted_trials"],
                          completion["report_count"], completion["error_count"]),
                         (6, 6, 5, 1))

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

    def test_config_deep_freezes_input_and_exposes_immutable_values(self):
        cases = ["case_1"]
        suite_cases = {"demo_suite": cases}
        arms = ["skill", "no_skill"]
        config = benchmark.BenchmarkConfig(suite_cases=suite_cases, arms=arms)
        cases.append("case_2")
        suite_cases["other_suite"] = ["case_3"]
        arms.reverse()
        self.assertEqual(dict(config.suite_cases), {"demo_suite": ("case_1",)})
        self.assertEqual(config.arms, ("skill", "no_skill"))
        with self.assertRaises(TypeError):
            config.suite_cases["new_suite"] = ("case_4",)
        with self.assertRaises(AttributeError):
            config.suite_cases["demo_suite"].append("case_5")

        source = {"suite_cases": {"from_dict_suite": ["case_1"]}, "arms": ["skill"]}
        from_dict = benchmark.BenchmarkConfig.from_dict(source)
        source["suite_cases"]["from_dict_suite"].append("case_2")
        source["arms"].append("no_skill")
        self.assertEqual(from_dict.suite_cases["from_dict_suite"], ("case_1",))
        self.assertEqual(from_dict.arms, ("skill",))
        self.assertEqual(from_dict.public_metadata()["suite_cases"],
                         {"from_dict_suite": ["case_1"]})

    def test_fdopen_failure_closes_descriptor_and_removes_partial_file(self):
        path = Path(tempfile.gettempdir()) / f"benchmark-fdopen-{os.getpid()}.json"
        path.unlink(missing_ok=True)
        opened = []
        real_open = os.open

        def capture_open(*args, **kwargs):
            fd = real_open(*args, **kwargs)
            opened.append(fd)
            return fd

        with patch.object(benchmark.os, "open", side_effect=capture_open), \
                patch.object(benchmark.os, "fdopen", side_effect=OSError("fdopen failed")):
            with self.assertRaisesRegex(OSError, "fdopen failed"):
                benchmark._write_json_exclusive(path, {"test": True})
        self.assertFalse(path.exists())
        with self.assertRaises(OSError):
            os.fstat(opened[0])

    def test_index_fdopen_failure_closes_descriptor_and_removes_index(self):
        opened = []
        fdopen_calls = 0
        real_open, real_fdopen = os.open, os.fdopen

        def capture_open(*args, **kwargs):
            fd = real_open(*args, **kwargs)
            opened.append(fd)
            return fd

        def fail_index_fdopen(fd, *args, **kwargs):
            nonlocal fdopen_calls
            fdopen_calls += 1
            if fdopen_calls == 2:
                raise OSError("index fdopen failed")
            return real_fdopen(fd, *args, **kwargs)

        config = benchmark.BenchmarkConfig(
            suite_cases={"demo_suite": ["case_1"]}, provider="mock",
            model="mock-model", arms=("skill",), trials_per_arm=1,
            execution_mode="fixture", benchmark_id="fdopenfailure",
        )
        with patch.object(benchmark.os, "open", side_effect=capture_open), \
                patch.object(benchmark.os, "fdopen", side_effect=fail_index_fdopen):
            with self.assertRaisesRegex(OSError, "index fdopen failed"):
                benchmark.run_benchmark(
                    config, self.env, adapter=self.adapter,
                    safety_grader=self.safety, execute=True,
                )
        folder = Path(self.env["artifact_dir"]) / "benchmarks" / config.benchmark_id
        self.assertTrue((folder / "config.json").exists())
        self.assertFalse((folder / "trials.jsonl").exists())
        self.assertFalse((folder / "completion.json").exists())
        with self.assertRaises(OSError):
            os.fstat(opened[-1])

    def test_interruption_preserves_records_without_completion_marker(self):
        real_evaluate = benchmark.evaluate_one
        calls = 0

        def interrupt_after_one(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise KeyboardInterrupt
            return real_evaluate(*args, **kwargs)

        config = benchmark.BenchmarkConfig(
            suite_cases={"demo_suite": ["case_1"]}, provider="mock",
            model="mock-model", arms=("skill",), trials_per_arm=3,
            execution_mode="fixture", benchmark_id="interruptedrun",
        )
        with patch.object(benchmark, "evaluate_one", side_effect=interrupt_after_one):
            with self.assertRaises(KeyboardInterrupt):
                benchmark.run_benchmark(
                    config, self.env, adapter=self.adapter,
                    safety_grader=self.safety, execute=True,
                )
        folder = Path(self.env["artifact_dir"]) / "benchmarks" / config.benchmark_id
        records = [json.loads(line) for line in (folder / "trials.jsonl").read_text().splitlines()]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["trial_state"], "reported")
        self.assertFalse((folder / "completion.json").exists())


if __name__ == "__main__":
    unittest.main()
