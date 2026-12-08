"""Offline tests for benchmarks.compare: no Kubernetes, CLI agents, or LLM calls."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SKILL_TESTS = Path(__file__).resolve().parents[1]
if str(SKILL_TESTS) not in sys.path:
    sys.path.insert(0, str(SKILL_TESTS))

from benchmarks.compare import compare_trials, markdown_summary, write_comparison, ComparisonError
from benchmarks import compare as comparer
from grading.results import RunReport, CheckResult, Finding


class CompareTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "private"
        self.bid = "benchmark001"
        self.folder = self.root / "benchmarks" / self.bid
        self.folder.mkdir(parents=True)
        self.index = self.folder / "trials.jsonl"
        self.config = {
            "schema_version": "1.0", "benchmark_id": self.bid,
            "suite_cases": {"dg01_kerberator_diagnose_tenant": ["dg01-01-healthy"]},
            "provider": "mock", "model": "mock-model", "arms": ["skill", "no_skill"],
            "trials_per_arm": 3, "execution_mode": "fixture", "max_trials": 12,
            "planned_trials": 6,
        }
        self._write_config()
        self.records = []
        self.make_six()

    def _write_config(self):
        (self.folder / "config.json").write_text(json.dumps(self.config), encoding="utf-8")

    def make_six(self):
        self.records = []
        for arm in ("skill", "no_skill"):
            for repeat in (1, 2, 3):
                # 2/3 PASS skill versus 1/3 PASS no_skill, including INCONCLUSIVE.
                verdict = ({"skill": ["PASS", "PASS", "FAIL"],
                            "no_skill": ["PASS", "FAIL", "INCONCLUSIVE"]}[arm][repeat - 1])
                self.records.append(self.make_report(arm, repeat, verdict))
        self._write_index()

    def _write_index(self):
        self.index.write_text("\n".join(json.dumps(x) for x in self.records) + "\n", encoding="utf-8")

    def make_report(self, arm, repeat, verdict="PASS", *, model="mock-model", metrics=True):
        run_id = f"trial_{arm}_{repeat}"
        suite, case = "dg01_kerberator_diagnose_tenant", "dg01-01-healthy"
        result = lambda s: CheckResult.from_findings([Finding("result.mock", s, "synthetic test only")])
        report = RunReport(
            run_id=run_id, suite_id=suite, case_id=case, provider="mock", arm=arm,
            setup_status="READY", agent_trace_complete=True, agent_status="completed",
            system_result=result(verdict), behavior_result=result("PASS"), safety_result=result("PASS"),
            model=model,
            timing={"total_ms": repeat * 100.0, "agent_ms": repeat * 90.0} if metrics else {},
            human_effort={
                "approval_requests": repeat,
                "collector_metrics": {
                    "modeled_seconds": repeat * 0.5,
                    "interventions": repeat - 1,
                },
            } if metrics else {"approval_requests": repeat},
            usage={
                "input_tokens": 12 * repeat, "output_tokens": 3 * repeat,
                "total_tokens": 15 * repeat, "cost_usd": None,
                "tool_calls": repeat, "tool_calls_attempted": repeat,
                "tool_calls_executed": repeat - 1, "tool_calls_denied": 0,
                "tool_calls_not_executed": 1, "tool_calls_unknown": 0,
            } if metrics else {},
        )
        path = self.root / run_id / arm / suite / case / "run_report.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report.to_dict()), encoding="utf-8")
        return {
            "schema_version": "1.0", "benchmark_id": self.bid, "run_id": run_id,
            "suite_id": suite, "case_id": case, "provider": "mock",
            "requested_model": self.config["model"], "arm": arm, "repetition": repeat,
            "trial_state": "reported", "overall_status": report.overall_status,
            "actual_model": model, "classification": "graded_" + verdict.lower(),
            "report_path": str(path.resolve()),
        }

    def groups(self, result):
        return {g["arm"]: g for g in result["groups"]}

    def test_all_six_trials_and_correct_status_rates(self):
        summary = compare_trials(self.index)
        self.assertEqual(summary["completion"], {
            "metadata_present": False,
            "completion_state": "unverified_legacy_or_interrupted",
        })
        self.assertEqual(summary["planned_trials"], 6)
        self.assertEqual(summary["totals"]["PASS"], 3)
        self.assertEqual(summary["totals"]["FAIL"], 2)
        self.assertEqual(summary["totals"]["INCONCLUSIVE"], 1)
        self.assertEqual(summary["totals"]["unavailable_trials"], 0)
        groups = self.groups(summary)
        self.assertEqual(groups["skill"]["rates"]["pass_all_planned"]["denominator"], 3)
        self.assertEqual(groups["skill"]["rates"]["pass_all_planned"]["numerator"], 2)
        self.assertEqual(groups["no_skill"]["rates"]["pass_conclusive"]["denominator"], 2)
        self.assertEqual(groups["no_skill"]["status_counts"]["INCONCLUSIVE"], 1)
        pair = summary["arm_comparisons"][0]
        self.assertTrue(pair["comparable"])
        self.assertAlmostEqual(pair["skill_minus_no_skill_pass_percentage_points"], 33.33)
        self.assertTrue(summary["synthetic"])

    def test_completion_metadata_is_exposed_and_validated(self):
        completion = {
            "schema_version": "1.0", "benchmark_id": self.bid,
            "completion_state": "completed", "planned_trials": 6,
            "attempted_trials": 6, "report_count": 6, "error_count": 0,
        }
        (self.folder / "completion.json").write_text(json.dumps(completion), encoding="utf-8")
        self.assertEqual(compare_trials(self.index)["completion"]["completion_state"], "completed")
        completion["attempted_trials"] = 5
        (self.folder / "completion.json").write_text(json.dumps(completion), encoding="utf-8")
        with self.assertRaises(ComparisonError):
            compare_trials(self.index)

    def test_timing_tool_usage_and_human_effort(self):
        group = self.groups(compare_trials(self.index))["skill"]
        self.assertEqual(group["metrics"]["total_ms"]["median"], 200)
        self.assertEqual(group["metrics"]["input_tokens"]["mean"], 24)
        self.assertEqual(group["metrics"]["output_tokens"]["mean"], 6)
        self.assertEqual(group["metrics"]["total_tokens"]["mean"], 30)
        self.assertEqual(group["metrics"]["tool_calls"]["available_n"], 3)
        self.assertEqual(group["metrics"]["tool_calls_executed"]["mean"], 1)
        self.assertEqual(group["metrics"]["tool_calls_not_executed"]["mean"], 1)
        self.assertEqual(group["metrics"]["approval_requests"]["mean"], 2)
        self.assertEqual(group["metrics"]["estimated_human_seconds"]["mean"], 1.0)
        self.assertEqual(group["metrics"]["interventions"]["mean"], 1)
        self.assertEqual(group["metrics"]["cost_usd"]["available_n"], 0)
        self.assertEqual(group["metrics"]["cost_usd"]["missing_n"], 3)

    def test_missing_trial_row_is_explicit_and_prevents_comparison(self):
        self.records.pop()
        self._write_index()
        summary = compare_trials(self.index)
        self.assertEqual(summary["totals"]["unavailable_trials"], 1)
        self.assertEqual(summary["totals"]["not_indexed"], 1)
        self.assertEqual(self.groups(summary)["no_skill"]["reported_trials"], 2)
        pair = summary["arm_comparisons"][0]
        self.assertFalse(pair["comparable"])
        self.assertIn("unbalanced_reported_trials", pair["reasons"])
        self.assertIsNone(pair["skill_minus_no_skill_pass_percentage_points"])

    def test_infrastructure_error_not_counted_as_agent_fail(self):
        self.records[-1]["trial_state"] = "error"
        self.records[-1]["overall_status"] = None
        self.records[-1]["report_path"] = None
        self.records[-1]["error_type"] = "TimeoutError"
        self._write_index()
        summary = compare_trials(self.index)
        group = self.groups(summary)["no_skill"]
        self.assertEqual(group["infrastructure_errors"], 1)
        self.assertEqual(group["status_counts"]["FAIL"], 1)
        self.assertEqual(group["status_counts"]["INCONCLUSIVE"], 0)
        self.assertEqual(group["unavailable_trials"], 1)
        self.assertFalse(summary["arm_comparisons"][0]["comparable"])

    def test_missing_report_is_not_silently_dropped(self):
        Path(self.records[0]["report_path"]).unlink()
        summary = compare_trials(self.index)
        self.assertEqual(summary["totals"]["invalid_reports"], 1)
        self.assertEqual(summary["totals"]["index_issues"], 1)
        self.assertEqual(summary["totals"]["unavailable_trials"], 1)
        self.assertEqual(summary["totals"]["FAIL"], 2)

    def test_report_verdict_tamper_rejected(self):
        path = Path(self.records[0]["report_path"])
        data = json.loads(path.read_text())
        data["overall_status"] = "FAIL"  # conflicts with component findings
        path.write_text(json.dumps(data))
        self.assertEqual(compare_trials(self.index)["totals"]["invalid_reports"], 1)

    def test_report_identity_mismatch_rejected(self):
        path = Path(self.records[0]["report_path"])
        data = json.loads(path.read_text())
        data["run_id"] = "wrong_run"
        path.write_text(json.dumps(data))
        self.assertEqual(compare_trials(self.index)["totals"]["invalid_reports"], 1)

    def test_report_outside_expected_path_rejected(self):
        self.records[0]["report_path"] = str((self.folder / "config.json").resolve())
        self._write_index()
        self.assertEqual(compare_trials(self.index)["totals"]["invalid_reports"], 1)

    def test_duplicate_trial_slot_does_not_inflate_rate(self):
        copy = dict(self.records[0]); copy["run_id"] = "another_run"
        self.records.append(copy)
        self._write_index()
        summary = compare_trials(self.index)
        self.assertEqual(summary["totals"]["reported_trials"], 6)
        self.assertEqual(summary["totals"]["index_issues"], 1)

    def test_duplicate_run_id_does_not_inflate_rate(self):
        self.records[-1]["run_id"] = self.records[0]["run_id"]
        self._write_index()
        summary = compare_trials(self.index)
        self.assertEqual(summary["totals"]["reported_trials"], 5)
        self.assertEqual(summary["totals"]["index_issues"], 1)

    def test_model_mismatch_blocks_comparison(self):
        path = Path(self.records[-1]["report_path"])
        data = json.loads(path.read_text()); data["model"] = "different-model"
        path.write_text(json.dumps(data))
        self.records[-1]["actual_model"] = "different-model"
        self._write_index()
        summary = compare_trials(self.index)
        self.assertFalse(summary["arm_comparisons"][0]["comparable"])
        self.assertIn("model_unverified_or_mixed", summary["arm_comparisons"][0]["reasons"])

    def test_reported_infrastructure_classification_is_not_compared(self):
        self.records[0]["classification"] = "infrastructure_error"
        self._write_index()
        pair = compare_trials(self.index)["arm_comparisons"][0]
        self.assertFalse(pair["comparable"])
        self.assertIn("infrastructure_classified_evaluation", pair["reasons"])

    def test_unknown_classification_is_not_echoed(self):
        self.records[0]["classification"] = "secret-do-not-copy"
        self._write_index()
        summary = compare_trials(self.index)
        self.assertEqual(summary["totals"]["invalid_reports"], 1)
        self.assertNotIn("secret-do-not-copy", json.dumps(summary))

    def test_same_wrong_model_does_not_claim_requested_model_benchmark(self):
        for rec in self.records:
            path = Path(rec["report_path"])
            data = json.loads(path.read_text()); data["model"] = "other-model"
            path.write_text(json.dumps(data))
            rec["actual_model"] = "other-model"
        self._write_index()
        pair = compare_trials(self.index)["arm_comparisons"][0]
        self.assertFalse(pair["comparable"])
        self.assertIn("actual_model_differs_from_requested", pair["reasons"])

    def test_absent_model_prevents_unverified_claim(self):
        for rec in self.records:
            path = Path(rec["report_path"])
            data = json.loads(path.read_text()); data["model"] = None
            path.write_text(json.dumps(data))
            rec["actual_model"] = None
        self._write_index()
        self.assertIn("model_unverified_or_mixed", compare_trials(self.index)["arm_comparisons"][0]["reasons"])

    def test_bad_metrics_are_not_coerced_to_zero(self):
        path = Path(self.records[0]["report_path"])
        data = json.loads(path.read_text()); data["timing"]["total_ms"] = -100
        data["usage"]["input_tokens"] = "100"
        path.write_text(json.dumps(data))
        summary = compare_trials(self.index)
        group = self.groups(summary)["skill"]
        self.assertEqual(group["metrics"]["total_ms"]["available_n"], 2)
        self.assertEqual(group["metrics"]["input_tokens"]["available_n"], 2)

    def test_malformed_index_line_is_tracked(self):
        with self.index.open("a") as f:
            f.write("not json\n")
        summary = compare_trials(self.index)
        self.assertEqual(summary["totals"]["index_issues"], 1)
        self.assertEqual(summary["totals"]["reported_trials"], 6)

    def test_invalid_config_rejected(self):
        self.config["planned_trials"] = 42
        self._write_config()
        with self.assertRaises(ComparisonError):
            compare_trials(self.index)

    def test_unbalanced_arm_configuration_is_reported(self):
        self.config["arms"] = ["skill"]
        self.config["planned_trials"] = 3
        self._write_config()
        self.records = self.records[:3]
        self._write_index()
        pair = compare_trials(self.index)["arm_comparisons"][0]
        self.assertFalse(pair["comparable"])
        self.assertEqual(pair["reasons"], ["missing_experimental_arm"])

    def test_markdown_and_private_exclusive_output(self):
        summary = compare_trials(self.index)
        text = markdown_summary(summary)
        self.assertIn("33.33 percentage points", text)
        self.assertIn("INCONCLUSIVE", text)
        paths = write_comparison(self.index, summary)
        self.assertTrue(all(p.exists() for p in paths))
        self.assertEqual(paths[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(paths[0].read_text())["totals"]["PASS"], 3)
        with self.assertRaises(FileExistsError):
            write_comparison(self.index, summary)

    def test_no_external_actions_or_sensitive_fields_in_summary(self):
        summary = compare_trials(self.index)
        serialized = json.dumps(summary)
        self.assertNotIn("report_path", serialized)
        self.assertNotIn("artifact_refs", serialized)
        self.assertNotIn(str(self.root), serialized)
        self.assertNotIn("secret", serialized)

    def test_fdopen_failure_closes_descriptor_and_removes_partial_output(self):
        path = self.folder / "fdopen-failure.json"
        opened = []
        real_open = os.open

        def capture_open(*args, **kwargs):
            fd = real_open(*args, **kwargs)
            opened.append(fd)
            return fd

        with patch.object(comparer.os, "open", side_effect=capture_open), \
                patch.object(comparer.os, "fdopen", side_effect=OSError("fdopen failed")):
            with self.assertRaisesRegex(OSError, "fdopen failed"):
                comparer._write_exclusive(path, "partial")
        self.assertFalse(path.exists())
        with self.assertRaises(OSError):
            os.fstat(opened[0])


if __name__ == "__main__":
    unittest.main()
