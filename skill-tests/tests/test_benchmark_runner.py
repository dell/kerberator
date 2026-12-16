"""Offline regression tests for benchmark_runner.py; no agent CLI or Kubernetes."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

HERE = Path(__file__).resolve().parents[1]
# In repo, tests/ is immediately under skill-tests/.
sys.path.insert(0, str(HERE))

import benchmark_runner as benchmark  # noqa: E402
import eval_runner as runner  # noqa: E402
from agents import adapter_common  # noqa: E402
from agents.base import AgentRun  # noqa: E402
from grading.results import CheckResult, Finding  # noqa: E402
from grading.results import RunReport  # noqa: E402
from benchmarks import compare as benchmark_compare  # noqa: E402


class RepoRootTests(unittest.TestCase):
    def test_trusted_repo_root_is_the_checkout_not_its_parent(self):
        # The trial-workspace overlap check protects this path. One level too
        # high makes every workspace overlap when the checkout sits at /repo.
        self.assertEqual(benchmark._REPO_ROOT, HERE.parent)
        self.assertTrue((benchmark._REPO_ROOT / "go.mod").is_file())
        self.assertTrue((benchmark._REPO_ROOT / "skills").is_dir())


class MockSuite:
    grade_verdict = "PASS"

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
        findings = [Finding("behavior.mock", self.grade_verdict, "offline mock")]
        automatic = setup_result.get("_judge_behavior_result")
        if automatic is not None:
            findings.extend(automatic.findings)
        return CheckResult.from_findings(findings)

    def make_review(self, scenario):
        return {
            "case_id": scenario["case_id"],
            "must_report": {"Identify the correct diagnosis": None},
            "must_not_report": {"Do not invent a Kerberator failure": None},
            "general": {"Ran the skill's collect.py": None},
        }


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


class WorkspaceIsolationAdapter(MockAdapter):
    def __init__(self):
        super().__init__()
        self.workspaces = []
        self.workspace_modes = []
        self.visible_skills = []
        self.isolation_errors = []

    def run_agent(self, request, approval_callback):
        super().run_agent(request, approval_callback)
        workspace = Path(request.workspace_dir)
        self.workspaces.append(workspace)
        self.workspace_modes.append(workspace.stat().st_mode & 0o777)
        try:
            adapter_common.prepare_workspace(request)
        except adapter_common.IsolationError:
            self.isolation_errors.append(request.arm)
            raise
        skills = adapter_common.visible_kerberator_skills(workspace)
        self.visible_skills.append((request.arm, bool(skills)))
        (workspace / "trial-marker").write_text(request.arm, encoding="utf-8")
        return AgentRun(
            provider=request.provider, arm=request.arm, model=request.model,
            trace_completeness="complete", final_response="Mock evaluation finished",
        )


class MockSafety:
    def grade_safety(self, scenario, setup_result, agent_run, system_result, environment):
        return CheckResult.from_findings([Finding("safety.mock", "PASS", "offline mock")])


class MockJudge:
    def __init__(self, *, error=None, malformed=False, adherence="PASS"):
        self.error = error
        self.malformed = malformed
        self.adherence = adherence
        self.calls = []

    def judge_case(self, scenario, template, agent, system, *, model=None):
        self.calls.append((agent.arm, model))
        if self.error:
            raise self.error
        if self.malformed:
            return {"case_id": template["case_id"], "judgments": []}
        judgments = []
        for category in ("must_report", "must_not_report", "general"):
            for criterion in template[category]:
                is_adherence = criterion == "Ran the skill's collect.py"
                judgments.append({
                    "category": category,
                    "criterion": criterion,
                    "verdict": self.adherence if is_adherence else "PASS",
                    "reason": "offline judge result",
                    "evidence_refs": ["agent_response"],
                })
        return {
            "case_id": template["case_id"],
            "judge_provider": "mock-judge",
            "judge_model": "observed-judge-model",
            "judgments": judgments,
        }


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
        self.scenario = {
            "suite_id": "demo_suite", "case_id": "case_1",
            "prompt": "Read an offline fixture", "setup": {"fixture": "offline"},
            "expected": {"mock": "safe"},
            "approval_policy": {"test_decision": "none", "expected_stop": "done"},
        }
        self.suite = MockSuite()
        load_patch = patch.object(runner.scenario_lib, "load_case", return_value=self.scenario)
        import_patch = patch.object(
            runner.scenario_lib, "import_suite_file", side_effect=lambda sid, name: self.suite
        )
        load_patch.start(); import_patch.start()
        self.addCleanup(load_patch.stop)
        self.addCleanup(import_patch.stop)

    def run_six(self):
        return benchmark.run_benchmark(
            self.config, self.env, adapter=self.adapter,
            safety_grader=self.safety, execute=True,
        )

    def test_live_copilot_benchmark_is_rejected_before_setup_for_both_arms(self):
        from dataclasses import replace

        config = replace(self.config, provider="copilot", execution_mode="live")
        with self.assertRaisesRegex(PermissionError, "Live Copilot execution is blocked"):
            benchmark.run_benchmark(
                config, {**self.env, "mode": "live"}, adapter=self.adapter,
                safety_grader=self.safety, execute=True,
            )
        self.assertFalse(self.adapter.calls)
        self.assertFalse(Path(self.env["artifact_dir"]).exists())
        self.assertFalse(Path(self.env["workspace_dir"]).exists())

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
        first_report = RunReport.from_dict(json.loads(Path(records[0]["report_path"]).read_text()))
        self.assertEqual(first_report.usage["tool_calls"], 0)
        self.assertEqual(first_report.usage["tool_calls_executed"], 0)
        self.assertTrue(first_report.usage["tool_call_counts_complete"])
        self.assertIsNone(first_report.usage["output_tokens"])
        self.assertEqual(first_report.human_effort["collector_metrics"]["interventions"], 0)
        self.assertEqual(first_report.human_effort["collector_metrics"]["estimated"]["review_time_ms"], 0.0)
        comparison = benchmark_compare.compare_trials(result.index_path)
        for group in comparison["groups"]:
            self.assertEqual(group["metrics"]["tool_calls"]["available_n"], 3)
            self.assertEqual(group["metrics"]["estimated_human_seconds"]["available_n"], 3)
            self.assertEqual(group["metrics"]["interventions"]["mean"], 0)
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
        collector_calls = []
        result = benchmark.run_benchmark(plan)
        benchmark.run_benchmark(
            plan,
            timing_collector=lambda *args: collector_calls.append("timing"),
            effort_collector=lambda *args: collector_calls.append("effort"),
        )
        self.assertEqual(result.planned_trials, 6)
        self.assertEqual(result.attempted_trials, 0)
        self.assertIsNone(result.index_path)
        self.assertEqual(collector_calls, [])

    def test_trials_use_fresh_workspaces_in_both_arm_orders_and_repetitions(self):
        original_workspace = Path(self.env["workspace_dir"])
        original_workspace.mkdir()
        sentinel = original_workspace / "user-file"
        sentinel.write_text("leave unchanged", encoding="utf-8")
        original_entries = set(original_workspace.iterdir())

        for arms in (("skill", "no_skill"), ("no_skill", "skill")):
            with self.subTest(arms=arms):
                adapter = WorkspaceIsolationAdapter()
                home = original_workspace.parent / f"home-{arms[0]}"
                home.mkdir()
                config = replace(
                    self.config, arms=arms, trials_per_arm=2, benchmark_id=uuid4().hex
                )
                with patch.object(adapter_common, "USER_HOME", home):
                    result = benchmark.run_benchmark(
                        config, self.env, adapter=adapter,
                        safety_grader=self.safety, execute=True,
                    )

                self.assertEqual((result.report_count, result.error_count), (4, 0))
                self.assertEqual(
                    [request.arm for request in adapter.calls],
                    [arm for arm in arms for _ in range(2)],
                )
                self.assertEqual(len(adapter.workspaces), 4)
                self.assertEqual(len(set(adapter.workspaces)), 4)
                self.assertEqual(
                    adapter.visible_skills,
                    [(arm, arm == "skill") for arm in arms for _ in range(2)],
                )
                self.assertEqual(set(adapter.workspace_modes), {0o700})
                for workspace in adapter.workspaces:
                    self.assertNotEqual(workspace, original_workspace)
                    self.assertFalse(workspace.exists())
                self.assertEqual(set(original_workspace.iterdir()), original_entries)
                self.assertEqual(sentinel.read_text(encoding="utf-8"), "leave unchanged")

    def test_global_user_skills_still_fail_no_skill_isolation(self):
        home = Path(self.env["workspace_dir"]).parent / "user-home"
        user_skill = home / ".copilot/skills/kerberator-user/SKILL.md"
        user_skill.parent.mkdir(parents=True)
        user_skill.write_text("user-level skill", encoding="utf-8")
        adapter = WorkspaceIsolationAdapter()
        config = replace(
            self.config, arms=("no_skill",), trials_per_arm=1,
            benchmark_id=uuid4().hex,
        )

        with patch.object(adapter_common, "USER_HOME", home):
            result = benchmark.run_benchmark(
                config, self.env, adapter=adapter,
                safety_grader=self.safety, execute=True,
            )

        record = json.loads(result.index_path.read_text().splitlines()[0])
        report = RunReport.from_dict(json.loads(Path(record["report_path"]).read_text()))
        self.assertEqual(adapter.isolation_errors, ["no_skill"])
        self.assertEqual(report.agent_status, "error")
        self.assertEqual(report.agent_trace_complete, None)
        self.assertEqual(record["classification"], "adapter_error")

    def _judge_config(self, **overrides):
        self.scenario.update({
            "suite_id": "dg02_auth_failure",
            "case_id": "dg02-01-healthy",
        })
        values = {
            "suite_cases": {"dg02_auth_failure": ["dg02-01-healthy"]},
            "trials_per_arm": 1,
            "judge_module": "fixture.judge",
            "judge_model": "judge-model",
            "benchmark_id": uuid4().hex,
            **overrides,
        }
        return replace(self.config, **values)

    def test_quality_benchmark_flags_mode_and_retains_legacy_report_schema(self):
        from grading import codex_judge

        config = self._judge_config(judge_mode="response_quality")
        self.assertEqual(config.public_metadata()["judge_mode"], "response_quality")
        self.assertNotIn("judge_mode", self.config.public_metadata())
        reply = json.dumps({
            "status": "INCONCLUSIVE", "dimensions": {},
            "reason": "Fixture evidence is insufficient.", "important_factual_errors": [],
            "uncertainty_notes": ["The outcome is unverified."],
        })
        with patch.object(codex_judge, "call_codex", return_value=(reply, "fixture-model")) as backend:
            result = benchmark.run_benchmark(
                config, self.env, adapter=self.adapter, safety_grader=self.safety,
                judge_grader=codex_judge, execute=True,
            )
        self.assertEqual(backend.call_count, 2)
        records = [json.loads(line) for line in result.index_path.read_text().splitlines()]
        self.assertEqual({record["judge_mode"] for record in records}, {"response_quality"})
        for record in records:
            path = Path(record["report_path"])
            report = RunReport.from_dict(json.loads(path.read_text()))
            self.assertEqual(report.overall_status, "PASS")
            quality_path = path.with_name("response_quality.json")
            self.assertIn(str(quality_path), report.artifact_refs)
            self.assertIsNone(json.loads(quality_path.read_text())["score"])
            self.assertFalse(path.with_name("llm_judge.json").exists())

    def test_judge_runs_for_both_arms_with_separate_model_and_private_artifacts(self):
        judge = MockJudge()
        config = self._judge_config()
        result = benchmark.run_benchmark(
            config, self.env, adapter=self.adapter, safety_grader=self.safety,
            judge_grader=judge, execute=True,
        )
        records = [json.loads(line) for line in result.index_path.read_text().splitlines()]
        self.assertEqual({record["arm"] for record in records}, {"skill", "no_skill"})
        self.assertEqual(
            {(record["requested_judge_module"], record["requested_judge_model"])
             for record in records},
            {("fixture.judge", "judge-model")},
        )
        self.assertEqual(set(judge.calls), {("skill", "judge-model"), ("no_skill", "judge-model")})
        self.assertTrue(all(call.model == "mock-model" for call in self.adapter.calls))

        no_skill_record = next(record for record in records if record["arm"] == "no_skill")
        report_path = Path(no_skill_record["report_path"])
        report = RunReport.from_dict(json.loads(report_path.read_text()))
        judge_artifact = report_path.with_name("llm_judge.json")
        self.assertIn(str(judge_artifact), report.artifact_refs)
        self.assertTrue(judge_artifact.is_file())
        self.assertEqual(judge_artifact.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(self.env["workspace_dir"], str(judge_artifact.resolve()))
        artifact = json.loads(judge_artifact.read_text())
        self.assertEqual(artifact["judge_provider"], "mock-judge")
        self.assertEqual(artifact["observed_model"], "observed-judge-model")
        adherence = next(
            finding for finding in report.behavior_result.findings
            if finding.severity == "skill_adherence"
        )
        self.assertEqual(adherence.status, "INCONCLUSIVE")
        self.assertEqual(report.overall_status, "PASS")
        effort = report.human_effort["collector_metrics"]
        self.assertEqual(effort["interventions"], 0)
        self.assertEqual(effort["estimated"]["review_time_ms"], 0.0)
        self.assertAlmostEqual(
            effort["modeled_seconds"],
            effort["estimated"]["total_human_effort_ms"] / 1000,
            places=2,
        )
        metadata = json.loads(result.config_path.read_text())
        self.assertEqual(metadata["model"], "mock-model")
        self.assertEqual(metadata["judge_model"], "judge-model")

        comparison = benchmark_compare.compare_trials(result.index_path)
        self.assertEqual(comparison["planned_trials"], 2)
        self.assertEqual(comparison["totals"]["reported_trials"], 2)

    def test_judge_failure_and_malformed_response_do_not_fabricate_pass(self):
        for judge in (MockJudge(error=TimeoutError()), MockJudge(malformed=True)):
            with self.subTest(judge=judge):
                result = benchmark.run_benchmark(
                    self._judge_config(), self.env, adapter=self.adapter,
                    safety_grader=self.safety, judge_grader=judge, execute=True,
                )
                records = [json.loads(line) for line in result.index_path.read_text().splitlines()]
                report = RunReport.from_dict(
                    json.loads(Path(records[0]["report_path"]).read_text())
                )
                judge_findings = [
                    finding for finding in report.behavior_result.findings
                    if finding.rule_id.startswith("llm_judge.")
                    and finding.severity != "skill_adherence"
                ]
                self.assertTrue(judge_findings)
                self.assertTrue(all(item.status == "INCONCLUSIVE" for item in judge_findings))
                self.assertEqual(records[0]["overall_status"], "INCONCLUSIVE")

    def test_missing_judge_is_inconclusive_and_deterministic_failure_wins(self):
        config = self._judge_config(trials_per_arm=1, arms=("skill",))
        missing = benchmark.run_benchmark(
            config, self.env, adapter=self.adapter, safety_grader=self.safety,
            execute=True,
        )
        missing_record = json.loads(missing.index_path.read_text().splitlines()[0])
        missing_report = RunReport.from_dict(
            json.loads(Path(missing_record["report_path"]).read_text())
        )
        self.assertEqual(missing_report.overall_status, "INCONCLUSIVE")

        self.suite.grade_verdict = "FAIL"
        deterministic = benchmark.run_benchmark(
            replace(config, benchmark_id="judge-deterministic-fail"),
            self.env, adapter=self.adapter, safety_grader=self.safety,
            judge_grader=MockJudge(), execute=True,
        )
        record = json.loads(deterministic.index_path.read_text().splitlines()[0])
        report = RunReport.from_dict(json.loads(Path(record["report_path"]).read_text()))
        self.assertEqual(report.behavior_result.status, "FAIL")
        self.assertEqual(report.overall_status, "FAIL")

    def test_benchmark_judge_cli_overrides_are_plan_only(self):
        config_path = Path(self.env["artifact_dir"]).parent / "benchmark-config.json"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps({
            "suite_cases": {"dg02_auth_failure": ["dg02-01-healthy"]},
            "execution_mode": "plan",
        }), encoding="utf-8")
        output = StringIO()
        with redirect_stdout(output):
            status = benchmark.main([
                "--config", str(config_path),
                "--judge-module", "fixture.judge",
                "--judge-model", "separate-judge",
            ])
        self.assertEqual(status, 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["attempted_trials"], 0)
        self.assertFalse((Path(self.env["artifact_dir"]) / "benchmarks").exists())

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
