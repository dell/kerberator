# SPDX-License-Identifier: MIT
# SPDX-FileCopyrightText: Copyright © 2026 Dell Technologies
import csv
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from benchmarks import export_results as exporter  # noqa: E402


class BenchmarkExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "private"
        self.output = self.base / "public"
        self.benchmark = "kerb-rq-v1-b-dg02-healthy-live-codex"
        source = exporter.SOURCES[self.benchmark]
        self.registry = patch.object(exporter, "SOURCES", {self.benchmark: source})
        self.registry.start()
        self.addCleanup(self.registry.stop)
        self.identifier = "a" * 32
        self.bucket = self.root / "cohort"
        self.index = self.bucket / "benchmarks" / self.benchmark / "trials.jsonl"
        self.index.parent.mkdir(parents=True)
        self.path = self.bucket / self.identifier / "skill" / exporter.SUITES["dg02"] / source[1] / "run_report.json"
        self.path.parent.mkdir(parents=True)
        identity = dict(suite_id=exporter.SUITES["dg02"], case_id=source[1], run_id=self.identifier,
                        provider="codex", arm="skill", agent_status="completed", overall_status="INCONCLUSIVE")
        self.row = dict(identity, benchmark_id=self.benchmark, repetition=1, trial_state="reported",
                        report_path=str(self.path), requested_model="gpt-6.2-sol")
        self.report = dict(identity, model="gpt-6.2-sol", agent_trace_complete=True,
                           usage={"input_tokens": 42}, timing={"total_ms": 500},
                           human_effort={"prompt": "UNAPPROVED_DATA"})
        self.metadata = dict(requested_model="gpt-6.2-sol", observed_model="UNAPPROVED_DATA")
        self.judge = dict(case_id=source[1], status="ASSESSED", score=92, reason="UNAPPROVED_DATA")
        self.write()

    def write(self, rows=None):
        rows = [self.row] if rows is None else rows
        self.index.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.index.with_name("completion.json").write_text(json.dumps(dict(
            attempted_trials=len(rows), report_count=sum(r["trial_state"] == "reported" for r in rows),
            error_count=sum(r["trial_state"] == "error" for r in rows))))
        for path, data in ((self.path, self.report), (self.path.with_name("runner_metadata.json"), self.metadata),
                           (self.path.with_name("response_quality.json"), self.judge)):
            path.write_text(json.dumps(data))

    def test_only_allowlisted_fields_and_missing_metadata(self):
        exporter.export(self.root, self.output)
        with (self.output / "dg02/trials.csv").open(newline="") as stream:
            row, = list(csv.DictReader(stream))
        self.assertEqual(tuple(row), exporter.FIELDS)
        self.assertEqual(row["requested_model"], "gpt-6.2-sol")
        self.assertEqual(row["observed_model"], "")
        self.assertEqual(row["cached_input_tokens"], "")
        self.assertEqual(row["skill_script_executed"], "")
        self.assertEqual(row["response_quality_score"], "92")
        for path in self.output.rglob("*.*"):
            self.assertNotIn("UNAPPROVED_DATA", path.read_text())
            self.assertNotIn(str(self.root), path.read_text())

    def test_unassessed_score_is_missing_and_errors_are_audit_only(self):
        self.judge.update(status="INCONCLUSIVE", score=99)
        other = dict(self.row, run_id="b" * 32, repetition=2, trial_state="error",
                     report_path=None, runner_error_stages={"private_field": "UNAPPROVED_DATA"})
        self.write([self.row, other])
        trials, audit = exporter.inventory(self.root)
        self.assertIsNone(trials["dg02"][0]["response_quality_score"])
        self.assertEqual(len(trials["dg02"]), 1)
        self.assertEqual(audit["dg02"], [{"benchmark_id": self.benchmark, "run_id": "b" * 32,
                                         "kind": "runner_error"}])

    def test_rejects_mismatch_invalid_metrics_duplicate_ids_and_unsafe_output(self):
        self.report["usage"]["input_tokens"] = True
        self.write()
        with self.assertRaisesRegex(ValueError, "numeric"):
            exporter.inventory(self.root)
        self.report["usage"]["input_tokens"] = 42
        self.report["case_id"] = "another-case"
        self.write()
        with self.assertRaisesRegex(ValueError, "provenance"):
            exporter.inventory(self.root)
        self.report["case_id"] = self.row["case_id"]
        self.write([self.row, dict(self.row, repetition=2)])
        with self.assertRaisesRegex(ValueError, "Duplicate benchmark run ID"):
            exporter.inventory(self.root)
        self.write()
        self.output.mkdir()
        (self.output / "dg02").symlink_to(self.path.parent, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "redirect"):
            exporter.export(self.root, self.output)

    def test_trace_adherence_never_exports_commands_or_output(self):
        trace = self.base / "codex" / self.identifier / "initial-0.jsonl"
        trace.parent.mkdir(parents=True)
        skill = ".agents/skills/kerberator-diagnose-auth-failure"
        commands = [(f"cat {skill}/SKILL.md; pwd", 0),
                    (f"cd {skill} && python3 scripts/collect.py 2>&1", 4)]
        trace.write_text("".join(json.dumps(dict(type="item.completed",
            item=dict(type="command_execution", command=cmd, exit_code=code,
                      aggregated_output="UNAPPROVED_DATA"))) + "\n" for cmd, code in commands))
        self.report["artifact_refs"] = [str(trace)]
        self.write()
        trial, = exporter.inventory(self.root)[0]["dg02"]
        self.assertIs(trial["skill_instructions_read"], True)
        self.assertIs(trial["skill_script_executed"], True)
        self.assertNotIn("UNAPPROVED_DATA", json.dumps(trial))
        self.assertEqual(exporter.command_words(f"echo python3 {skill}/scripts/collect.py")[0][0], "echo")

    def test_dg02_singleton_repetition_comes_from_reviewed_slot(self):
        benchmark = "kerb-rq-v1-b-dg02-down-live-codex-convergence-r1-no-skill-r2"
        self.assertEqual(exporter.trial_repetition(benchmark, "no_skill", 1), 2)
        for arm, repetition in (("skill", 1), ("no_skill", 2)):
            with self.assertRaisesRegex(ValueError, "disagrees"):
                exporter.trial_repetition(benchmark, arm, repetition)
        self.assertEqual(exporter.trial_repetition(self.benchmark, "no_skill", 2), 2)
