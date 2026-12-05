"""Offline tests for benchmarks/validate_results.py. No cluster, no agents."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

from benchmarks import validate_results as vr  # noqa: E402
from grading.results import CheckResult, Finding, RunReport  # noqa: E402


def check(status="PASS"):
    return CheckResult(status, [Finding("r1", status, "synthetic test finding")])


def make_report(run_id="run1", suite="dg01_x", case="dg01-01", arm="skill",
                provider="claude", model="m1", **kw) -> dict:
    base = dict(run_id=run_id, suite_id=suite, case_id=case, arm=arm, provider=provider,
                setup_status="READY", agent_trace_complete=True, agent_status="completed",
                system_result=check(), behavior_result=check(), safety_result=check(), model=model)
    base.update(kw)
    return RunReport(**base).to_dict()


def trial(rep: dict, **kw) -> dict:
    """A trial record in the format benchmark_runner.py writes."""
    t = dict(schema_version="1.0", benchmark_id="b1", run_id=rep["run_id"], suite_id=rep["suite_id"],
             case_id=rep["case_id"], provider=rep["provider"], requested_model=rep["model"],
             arm=rep["arm"], repetition=1, trial_state="reported", overall_status=rep["overall_status"],
             classification="agent_result", report_path=None, actual_model=rep["model"],
             setup_status=rep["setup_status"], agent_status=rep["agent_status"])
    t.update(kw)
    return t


def error_trial(run_id="e1", suite="dg01_x", case="dg01-01", arm="skill", repetition=1, **kw) -> dict:
    t = dict(schema_version="1.0", benchmark_id="b1", run_id=run_id, suite_id=suite, case_id=case,
             provider="claude", requested_model="m1", arm=arm, repetition=repetition, trial_state="error",
             overall_status=None, classification="infrastructure_error", report_path=None,
             error_type="RuntimeError")
    t.update(kw)
    return t


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.reports = self.root / "runs"
        self.trials = self.root / "trials.jsonl"

    def write_report(self, rep: dict) -> Path:
        d = self.reports / rep["run_id"] / rep["arm"] / rep["suite_id"] / rep["case_id"]
        d.mkdir(parents=True, exist_ok=True)
        p = d / "run_report.json"
        p.write_text(json.dumps(rep))
        return p

    def indexed(self, rep: dict, **kw) -> dict:
        """Write the report and return its trial record with an absolute report_path."""
        p = self.write_report(rep)
        return trial(rep, report_path=str(p), **kw)

    def write_trials(self, records: list) -> None:
        self.trials.write_text("\n".join(r if isinstance(r, str) else json.dumps(r) for r in records) + "\n")

    def write_config(self, **kw) -> Path:
        cfg = dict(schema_version="1.0", benchmark_id="b1", provider="claude", model="m1",
                   arms=["skill", "no_skill"], trials_per_arm=1, execution_mode="plan",
                   suite_cases={"dg01_x": ["dg01-01"]}, max_trials=10, planned_trials=2)
        cfg.update(kw)
        p = self.root / "config.json"
        p.write_text(json.dumps(cfg))
        return p

    def codes(self, result, level=None):
        return [f.code for f in result.findings if level is None or f.level == level]

    def run_validate(self, **kw):
        return vr.validate(self.reports if self.reports.exists() else None,
                           self.trials if self.trials.exists() else None, **kw)


class ReportTests(Base):
    def test_valid_reports_pass(self):
        for r in (make_report("a"), make_report("b", arm="no_skill")):
            self.write_report(r)
        res = self.run_validate(require_both_arms=True)
        self.assertEqual(self.codes(res, "error"), [])
        self.assertEqual(res.counts["reports"], 2)

    def test_missing_field(self):
        rep = make_report()
        p = self.write_report(rep)
        del rep["suite_id"]
        p.write_text(json.dumps(rep))
        self.assertIn("invalid_fields", self.codes(self.run_validate(), "error"))

    def test_unknown_field_is_rejected(self):
        rep = make_report()
        rep["surprise"] = 1
        self.write_report(rep)
        self.assertIn("invalid_fields", self.codes(self.run_validate(), "error"))

    def test_wrong_field_type(self):
        rep = make_report()
        rep["usage"] = ["not", "an", "object"]
        self.write_report(rep)
        self.assertIn("invalid_fields", self.codes(self.run_validate(), "error"))

    def test_bad_arm_rejected_by_shared_contract(self):
        rep = make_report()
        rep["arm"] = "with_skill"
        self.write_report(rep)
        self.assertIn("invalid_report", self.codes(self.run_validate(), "error"))

    def test_mismatched_overall_status(self):
        rep = make_report(system_result=check("FAIL"))
        rep["overall_status"] = "PASS"
        self.write_report(rep)
        self.assertIn("invalid_report", self.codes(self.run_validate(), "error"))

    def test_component_status_conflicts_with_findings(self):
        rep = make_report()
        rep["system_result"]["findings"][0]["status"] = "FAIL"
        self.write_report(rep)
        self.assertIn("invalid_report", self.codes(self.run_validate(), "error"))

    def test_corrupted_json(self):
        p = self.write_report(make_report())
        p.write_text('{"run_id": "run1", ')
        self.assertIn("corrupted_report", self.codes(self.run_validate(), "error"))

    def test_deeply_nested_json_is_corrupted_not_a_crash(self):
        p = self.write_report(make_report())
        p.write_text("[" * 100000 + "]" * 100000)
        res = self.run_validate()
        self.assertIn("corrupted_report", self.codes(res, "error"))

    def test_deeply_nested_value_inside_a_report_is_an_error_not_a_crash(self):
        rep = make_report()
        p = self.write_report(rep)
        text = json.dumps(rep)[:-1] + ', "usage": ' + "[" * 900 + "]" * 900 + "}"
        p.write_text(text)
        res = self.run_validate()
        self.assertTrue(res.errors)

    def test_report_not_an_object(self):
        p = self.write_report(make_report())
        p.write_text("[1, 2]")
        self.assertIn("invalid_report", self.codes(self.run_validate(), "error"))

    def test_duplicate_run_ids_across_reports(self):
        self.write_report(make_report("same", case="dg01-01"))
        self.write_report(make_report("same", case="dg01-02"))
        self.assertIn("duplicate_run_id", self.codes(self.run_validate(), "error"))

    def test_no_reports_found(self):
        self.reports.mkdir()
        self.assertIn("no_reports", self.codes(self.run_validate(), "error"))

    def test_symlinked_report_is_not_followed(self):
        real = self.write_report(make_report("real"))
        d = self.reports / "link" / "skill" / "s" / "c"
        d.mkdir(parents=True)
        os.symlink(real, d / "run_report.json")
        res = self.run_validate()
        self.assertIn("symlinked_report", self.codes(res, "error"))
        self.assertEqual(res.counts["reports"], 1)

    def test_folder_names_that_do_not_match_report(self):
        p = self.write_report(make_report())
        moved = self.reports / "x" / "skill" / "other_suite" / "other_case"
        moved.mkdir(parents=True)
        p.rename(moved / "run_report.json")
        self.assertIn("path_mismatch", self.codes(self.run_validate(), "warning"))


class TrialTests(Base):
    def test_valid_trials_pass(self):
        a, b = make_report("a"), make_report("b", arm="no_skill")
        self.write_trials([self.indexed(a), self.indexed(b)])
        res = self.run_validate()
        self.assertEqual(self.codes(res, "error"), [])
        self.assertEqual(res.counts["trials"], 2)

    def test_reported_trial_without_report_path_is_missing_evidence(self):
        # A PASS row with no evidence must not validate.
        rep = make_report()
        self.write_trials([trial(rep, report_path=None)])
        self.assertIn("missing_evidence", self.codes(self.run_validate(), "error"))

    def test_trials_with_no_reports_dir_still_need_the_report_files(self):
        rep = make_report()
        self.write_trials([trial(rep, report_path=str(self.root / "gone" / "run_report.json"))])
        res = self.run_validate()
        self.assertIn("missing_report", self.codes(res, "error"))

    def test_status_mismatch_between_trial_and_report(self):
        rep = make_report(system_result=check("FAIL"))
        self.write_trials([self.indexed(rep, overall_status="PASS")])
        self.assertIn("trial_report_mismatch", self.codes(self.run_validate(), "error"))

    def test_metadata_mismatch(self):
        rep = make_report()
        for field, value in (("provider", "copilot"), ("arm", "no_skill"), ("case_id", "dg01-99"),
                             ("actual_model", "other"), ("agent_status", "error"), ("setup_status", "BLOCKED")):
            with self.subTest(field=field):
                self.write_trials([self.indexed(rep, **{field: value})])
                self.assertIn("trial_report_mismatch", self.codes(self.run_validate(), "error"))

    def test_relative_report_path_resolves_from_trials_file(self):
        rep = make_report()
        self.write_report(rep)
        self.write_trials([trial(rep, report_path="runs/run1/skill/dg01_x/dg01-01/run_report.json")])
        self.assertEqual(self.codes(self.run_validate(), "error"), [])

    def test_report_without_trial_is_a_warning(self):
        a, b = make_report("a"), make_report("b")
        self.write_report(b)
        self.write_trials([self.indexed(a)])
        res = self.run_validate()
        self.assertIn("orphan_report", self.codes(res, "warning"))
        self.assertEqual(self.codes(res, "error"), [])

    def test_duplicate_run_id_in_trials(self):
        rec = self.indexed(make_report())
        self.write_trials([rec, rec])
        self.assertIn("duplicate_run_id", self.codes(self.run_validate(), "error"))

    def test_corrupted_trial_line_is_reported_and_others_still_checked(self):
        self.write_trials(["{not json", self.indexed(make_report())])
        self.assertEqual(self.codes(self.run_validate(), "error"), ["corrupted_trial"])

    def test_deeply_nested_trial_line_is_not_a_crash(self):
        self.write_trials(["[" * 100000 + "]" * 100000])
        self.assertIn("corrupted_trial", self.codes(self.run_validate(), "error"))

    def test_record_containing_unicode_line_separator_is_read_whole(self):
        rep = make_report()
        rec = self.indexed(rep, classification="a b")
        self.trials.write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")
        res = self.run_validate()
        self.assertEqual(self.codes(res, "error"), [])
        self.assertEqual(res.counts["trials"], 1)

    def test_invalid_trial_fields(self):
        rep = make_report()
        good = self.indexed(rep)
        bad = [dict(good, overall_status="PASSED"), dict(good, arm="x"), dict(good, repetition=0),
               dict(good, provider=""), dict(good, trial_state="done"),
               {k: v for k, v in good.items() if k != "case_id"}]
        for rec in bad:
            with self.subTest(rec=rec):
                self.write_trials([rec])
                self.assertIn("invalid_trial", self.codes(self.run_validate(), "error"))

    def test_runner_error_trial_is_a_warning_not_a_result_or_failure(self):
        self.write_trials([error_trial()])
        res = self.run_validate()
        self.assertEqual(self.codes(res, "error"), [])
        self.assertIn("trial_error", self.codes(res, "warning"))
        self.assertEqual(res.counts["trial_errors"], 1)

    def test_error_trial_must_not_carry_a_status_or_report(self):
        self.write_trials([error_trial(overall_status="PASS")])
        self.assertIn("invalid_trial", self.codes(self.run_validate(), "error"))


class ConfigTests(Base):
    def two_arm_trials(self, **kw):
        a, b = make_report("a"), make_report("b", arm="no_skill")
        self.write_trials([self.indexed(a), self.indexed(b)])

    def test_complete_benchmark_with_config_and_completion_is_ok(self):
        self.two_arm_trials()
        self.write_config()
        (self.root / "completion.json").write_text(json.dumps(
            {"completion_state": "completed", "attempted_trials": 2, "planned_trials": 2}))
        res = self.run_validate()
        self.assertEqual(self.codes(res, "error"), [])
        self.assertEqual(self.codes(res, "warning"), [])

    def test_case_that_never_ran_is_flagged(self):
        self.two_arm_trials()
        self.write_config(suite_cases={"dg01_x": ["dg01-01", "dg01-02"]}, planned_trials=4)
        res = self.run_validate()
        self.assertEqual(self.codes(res, "error").count("missing_planned_trials"), 2)

    def test_whole_suite_that_never_ran_is_flagged(self):
        self.two_arm_trials()
        self.write_config(suite_cases={"dg01_x": ["dg01-01"], "op04_y": ["op04-01"]}, planned_trials=4)
        self.assertIn("missing_planned_trials", self.codes(self.run_validate(), "error"))

    def test_missing_arm_is_flagged_from_config(self):
        self.write_trials([self.indexed(make_report("a"))])
        self.write_config()
        self.assertIn("missing_planned_trials", self.codes(self.run_validate(), "error"))

    def test_too_few_and_too_many_trials(self):
        self.two_arm_trials()
        self.write_config(trials_per_arm=2, planned_trials=4)
        self.assertIn("incomplete_config", self.codes(self.run_validate(), "error"))
        self.write_config(trials_per_arm=1, planned_trials=2)
        extra = self.indexed(make_report("c"), repetition=2)
        self.write_trials([self.indexed(make_report("a")), self.indexed(make_report("b", arm="no_skill")), extra])
        self.assertIn("extra_trials", self.codes(self.run_validate(), "error"))

    def test_unplanned_trial_and_wrong_provider(self):
        self.write_trials([self.indexed(make_report("a", case="dg01-77")),
                           self.indexed(make_report("b", arm="no_skill"), provider="claude")])
        self.write_config()
        self.assertIn("unplanned_trial", self.codes(self.run_validate(), "error"))

    def test_error_trials_count_as_attempts_but_warn(self):
        self.write_trials([self.indexed(make_report("a")), error_trial("e", arm="no_skill")])
        self.write_config()
        res = self.run_validate()
        self.assertEqual(self.codes(res, "error"), [])
        self.assertIn("trial_errors", self.codes(res, "warning"))

    def test_duplicate_repetition(self):
        self.write_trials([self.indexed(make_report("a")), self.indexed(make_report("b"))])
        self.write_config(arms=["skill"], trials_per_arm=2, planned_trials=2)
        self.assertIn("duplicate_repetition", self.codes(self.run_validate(), "error"))

    def test_completion_mismatch(self):
        self.two_arm_trials()
        self.write_config()
        (self.root / "completion.json").write_text(json.dumps(
            {"completion_state": "completed", "attempted_trials": 5, "planned_trials": 2}))
        self.assertIn("completion_mismatch", self.codes(self.run_validate(), "error"))

    def test_missing_completion_marker_warns(self):
        self.two_arm_trials()
        self.write_config()
        self.assertIn("no_completion_marker", self.codes(self.run_validate(), "warning"))

    def test_invalid_config(self):
        self.two_arm_trials()
        (self.root / "config.json").write_text('{"suite_cases": 5}')
        self.assertIn("invalid_config", self.codes(self.run_validate(), "error"))

    def test_explicit_config_path(self):
        self.two_arm_trials()
        cfg = self.write_config(suite_cases={"dg01_x": ["dg01-01", "dg01-02"]}, planned_trials=4)
        cfg.rename(self.root / "elsewhere.json")
        res = vr.validate(None, self.trials, config=self.root / "elsewhere.json")
        self.assertIn("missing_planned_trials", self.codes(res, "error"))

    def test_without_config_warns_that_missing_cases_cannot_be_detected(self):
        self.two_arm_trials()
        res = self.run_validate()
        self.assertIn("no_config", self.codes(res, "warning"))

    def test_without_config_expected_trials_and_both_arms(self):
        self.write_trials([self.indexed(make_report("a"))])
        self.assertIn("incomplete_config", self.codes(self.run_validate(require_both_arms=True), "error"))
        self.assertIn("incomplete_config", self.codes(self.run_validate(expected_trials=3), "error"))
        self.assertNotIn("incomplete_config", self.codes(self.run_validate(), "error"))

    def test_missing_model_warns(self):
        rep = make_report("a", model=None)
        self.write_trials([self.indexed(rep, actual_model=None)])
        self.assertIn("missing_model", self.codes(self.run_validate(), "warning"))


class BaselineTests(Base):
    HEADER = ",".join(vr.BASELINE_COLUMNS)

    def run_baseline(self, rows: list[str], header=None):
        p = self.root / "human_baselines.csv"
        p.write_text((header or self.HEADER) + "\n" + "\n".join(rows) + ("\n" if rows else ""))
        res = vr.ValidationResult()
        res.counts.update(vr.validate_baselines(p, res))
        return res

    def test_header_only_is_valid(self):
        self.assertEqual(self.run_baseline([]).errors, [])

    def test_real_row_valid(self):
        res = self.run_baseline(["dg01_x,dg01-01,eval-1,completed,95.5,1,2026-11-30,kind local,notes.md,,false"])
        self.assertEqual(res.errors, [])
        self.assertEqual(res.counts["baseline_rows"], 1)

    def test_synthetic_rows_are_skipped_not_validated(self):
        res = self.run_baseline(["x,y,,bogus,abc,-1,,,,example,true"])
        self.assertEqual(res.errors, [])
        self.assertEqual(res.counts["baseline_synthetic_skipped"], 1)
        self.assertEqual(res.counts["baseline_rows"], 0)

    def test_bad_values(self):
        for row in ("s,c,e,done,5,0,2026-11-30,,,,false",
                    "s,c,e,completed,abc,0,2026-11-30,,,,false",
                    "s,c,e,completed,5,-2,2026-11-30,,,,false",
                    "s,c,,completed,5,0,2026-11-30,,,,false",
                    "s,c,e,completed,5,0,2026-11-30,,,,maybe",
                    "s,c,e,completed,nan,0,2026-11-30,,,,false",
                    "s,c,e,completed,inf,0,2026-11-30,,,,false",
                    "s,c,e,completed,-inf,0,2026-11-30,,,,false",
                    "s,c,e,completed,5,0,notadate,,,,false",
                    "s,c,e,completed,5,0,,,,,false",
                    "s,c,e,completed,5,0,2026-13-45,,,,false"):
            with self.subTest(row=row):
                self.assertTrue(self.run_baseline([row]).errors)

    def test_date_with_time_is_accepted(self):
        res = self.run_baseline(["s,c,e,completed,5,0,2026-11-30T14:05:00,,,,false"])
        self.assertEqual(res.errors, [])

    def test_wrong_columns(self):
        self.assertIn("baseline_columns", [f.code for f in self.run_baseline([], header="a,b").errors])

    def test_shipped_template_is_valid_and_has_no_data(self):
        res = vr.ValidationResult()
        counts = vr.validate_baselines(HERE / "benchmarks" / "human_baselines.csv", res)
        self.assertEqual(res.errors, [])
        self.assertEqual(counts, {"baseline_rows": 0, "baseline_synthetic_skipped": 0})


class CliAndSafetyTests(Base):
    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = vr.main(list(args))
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_exit_codes(self):
        self.write_report(make_report())
        self.assertEqual(self.cli("--reports", str(self.reports))[0], 0)
        bad = make_report("bad")
        bad["arm"] = "x"
        self.write_report(bad)
        self.assertEqual(self.cli("--reports", str(self.reports))[0], 1)
        self.assertEqual(self.cli("--reports", str(self.root / "missing"))[0], 3)
        self.assertEqual(self.cli()[0], 2)

    def test_strict_turns_warnings_into_failure(self):
        a, b = make_report("a"), make_report("b")
        self.write_report(b)
        self.write_trials([self.indexed(a)])
        args = ("--reports", str(self.reports), "--trials", str(self.trials))
        self.assertEqual(self.cli(*args)[0], 0)
        self.assertEqual(self.cli(*args, "--strict")[0], 1)

    def test_config_flag_needs_trials(self):
        self.assertEqual(self.cli("--config", str(self.write_config()))[0], 2)

    def test_json_output_parses(self):
        self.write_report(make_report())
        code, out, _ = self.cli("--reports", str(self.reports), "--json")
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["ok"])

    def test_inputs_are_never_modified(self):
        p = self.write_report(make_report("a"))
        bad = self.write_report(make_report("b"))
        bad.write_text("{broken")
        self.write_trials([self.indexed(make_report("a"))])
        cfg = self.write_config()
        before = {f: (f.read_bytes(), f.stat().st_mtime_ns) for f in (p, bad, self.trials, cfg)}
        listing = sorted(str(x) for x in self.root.rglob("*"))
        self.cli("--reports", str(self.reports), "--trials", str(self.trials))
        self.assertEqual(before, {f: (f.read_bytes(), f.stat().st_mtime_ns) for f in before})
        self.assertEqual(listing, sorted(str(x) for x in self.root.rglob("*")))

    def test_output_file_is_new_and_never_overwritten(self):
        self.write_report(make_report())
        out = self.root / "findings.txt"
        self.assertEqual(self.cli("--reports", str(self.reports), "--output", str(out))[0], 0)
        self.assertEqual(oct(out.stat().st_mode & 0o777), "0o600")
        out.write_text("keep me")
        self.assertEqual(self.cli("--reports", str(self.reports), "--output", str(out))[0], 3)
        self.assertEqual(out.read_text(), "keep me")

    def test_validator_reuses_shared_contract(self):
        self.assertIs(vr.RunReport, RunReport)
        rep = make_report()
        rep["overall_status"] = "FAIL"
        self.write_report(rep)
        self.assertIn("invalid_report", self.codes(self.run_validate(), "error"))


class NoContentEchoTests(Base):
    """Nothing taken from a file may appear in the output, only types and plain IDs."""
    SECRET = "password=hunter2"

    def output_for(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            vr.main(list(args))
        return out.getvalue()

    def test_unexpected_report_key_is_not_printed(self):
        rep = make_report()
        rep[self.SECRET] = 1
        self.write_report(rep)
        self.assertNotIn("hunter2", self.output_for("--reports", str(self.reports)))

    def test_bad_value_in_a_report_is_not_printed(self):
        rep = make_report()
        rep["system_result"]["findings"][0]["severity"] = self.SECRET
        self.write_report(rep)
        self.assertNotIn("hunter2", self.output_for("--reports", str(self.reports)))

    def test_finding_text_is_not_printed(self):
        rep = make_report()
        rep["system_result"]["findings"][0]["reason"] = self.SECRET
        rep["system_result"]["findings"][0]["status"] = "FAIL"
        self.write_report(rep)
        self.assertNotIn("hunter2", self.output_for("--reports", str(self.reports)))

    def test_ids_and_values_in_trial_files_are_not_printed(self):
        rep = make_report()
        rec = self.indexed(rep)
        for field in ("run_id", "suite_id", "case_id", "provider", "overall_status", "trial_state", "error_type"):
            with self.subTest(field=field):
                self.write_trials([dict(rec, **{field: self.SECRET})])
                self.assertNotIn("hunter2", self.output_for("--trials", str(self.trials)))
        self.write_trials([error_trial(error_type=self.SECRET)])
        self.assertNotIn("hunter2", self.output_for("--trials", str(self.trials)))

    def test_config_values_are_not_printed(self):
        a = make_report("a")
        self.write_trials([self.indexed(a)])
        self.write_config(suite_cases={self.SECRET: ["c"]}, planned_trials=2)
        self.assertNotIn("hunter2", self.output_for("--trials", str(self.trials)))

    def test_completion_values_are_not_printed(self):
        self.write_trials([self.indexed(make_report("a"))])
        (self.root / "completion.json").write_text(json.dumps({"attempted_trials": self.SECRET}))
        self.assertNotIn("hunter2", self.output_for("--trials", str(self.trials)))

    def test_corrupted_json_text_is_not_printed(self):
        p = self.write_report(make_report())
        p.write_text('{"note": "password=hunter2", ')
        self.assertNotIn("hunter2", self.output_for("--reports", str(self.reports)))


if __name__ == "__main__":
    unittest.main()
