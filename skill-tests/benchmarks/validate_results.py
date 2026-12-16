#!/usr/bin/env python3
"""Validate benchmark output before comparison or reporting. Read-only.

Inputs
------
* ``--reports DIR``   a directory tree of ``run_report.json`` files, as written
  by ``eval_runner.evaluate_one``.
* ``--trials FILE``   the ``trials.jsonl`` index written by ``benchmark_runner.py``.
  One JSON object per line. Fields used:

      run_id, suite_id, case_id, arm, provider, trial_state   (required)
      trial_state "reported": overall_status and report_path are required
      trial_state "error":    overall_status and report_path must be null
      repetition, actual_model, setup_status, agent_status    (optional)

  ``report_path`` may be absolute or relative to the trials file.
* ``--config FILE``   the benchmark's ``config.json``. If omitted, a
  ``config.json`` next to the trials file is used when present. With a config,
  planned suites, cases, arms and trial counts are checked, so a case that
  never ran is an error. A ``completion.json`` next to the trials file is
  cross-checked too. Without a config, a case that never ran cannot be
  detected, and a warning says so.
* ``--baselines FILE`` optional ``human_baselines.csv``; rows with
  ``is_synthetic`` true are counted but never validated as real data.

Trials that crashed before producing a report are ``trial_state: error``. They
are reported as trial errors, kept apart from agent FAILs, and never counted as
results. A ``reported`` trial with no usable report is an error: a PASS with no
evidence behind it is not valid.

It never decides what PASS, FAIL or INCONCLUSIVE mean: every report is loaded
with ``RunReport.from_dict`` from ``grading/results.py``.

Nothing is modified. Findings go to stdout, or to a NEW file with ``--output``
(an existing file is never overwritten). Report contents are never echoed:
errors raised while loading a file are shown by exception type only, and IDs
taken from files are shown only if they look like plain identifiers.

Exit codes: 0 no errors, 1 validation errors found, 3 usage or I/O failure.
Warnings alone exit 0 unless ``--strict`` is given.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from grading.results import STATUSES, RunReport  # noqa: E402

REPORT_NAME = "run_report.json"
MAX_REPORT_BYTES = 5 * 1024 * 1024
ARMS = ("skill", "no_skill")
TRIAL_STATES = ("reported", "error")
TRIAL_REQUIRED = ("run_id", "suite_id", "case_id", "arm", "provider", "trial_state")
# Fields compared between a trial record and its underlying report.
TRIAL_COMPARED = ("run_id", "suite_id", "case_id", "arm", "provider")
BASELINE_COLUMNS = (
    "suite_id", "case_id", "evaluator_id", "completion_status",
    "execution_time_seconds", "manual_intervention_count", "measured_on",
    "measurement_conditions", "evidence_ref", "notes", "is_synthetic",
)
BASELINE_STATUSES = ("completed", "failed", "abandoned")
ERROR, WARNING = "error", "warning"
_PLAIN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def _safe(value: Any) -> str:
    """Show an ID taken from a file only if it looks like a plain identifier."""
    return value if isinstance(value, str) and _PLAIN_ID.match(value) else "<unprintable>"


def _label(exc: BaseException) -> str:
    """Exception TYPE only. Messages can contain the file's own text."""
    if isinstance(exc, json.JSONDecodeError):
        return f"JSONDecodeError at line {exc.lineno} column {exc.colno}"
    if isinstance(exc, RecursionError):
        return "nested too deeply"
    return type(exc).__name__


@dataclass
class ValidationFinding:
    level: str
    code: str
    message: str
    path: str | None = None
    run_id: str | None = None

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v is not None}


@dataclass
class ValidationResult:
    findings: list[ValidationFinding] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def errors(self) -> list[ValidationFinding]:
        return [f for f in self.findings if f.level == ERROR]

    @property
    def warnings(self) -> list[ValidationFinding]:
        return [f for f in self.findings if f.level == WARNING]

    def add(self, level: str, code: str, message: str, path: Any = None, run_id: Any = None) -> None:
        self.findings.append(ValidationFinding(
            level, code, message, str(path) if path is not None else None,
            _safe(run_id) if run_id is not None else None))

    def to_dict(self) -> dict:
        return {"ok": not self.errors, "errors": len(self.errors), "warnings": len(self.warnings),
                "counts": self.counts, "findings": [f.to_dict() for f in self.findings]}


# ------------------------------------------------------------------ reports

def find_reports(root: Path, result: ValidationResult) -> list[Path]:
    """Collect run_report.json files. Symlinks are reported, never followed."""
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in sorted(filenames):
            if name != REPORT_NAME:
                continue
            p = Path(dirpath) / name
            if p.is_symlink():
                result.add(ERROR, "symlinked_report", "report file is a symlink; not followed", p)
            else:
                found.append(p)
        dirnames.sort()
    return found


def load_report(path: Path, result: ValidationResult) -> RunReport | None:
    try:
        if path.stat().st_size > MAX_REPORT_BYTES:
            result.add(ERROR, "report_too_large", f"report exceeds {MAX_REPORT_BYTES} bytes", path)
            return None
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        result.add(ERROR, "missing_report", "report file does not exist", path)
        return None
    except (OSError, UnicodeDecodeError) as exc:
        result.add(ERROR, "unreadable_report", f"cannot read report ({_label(exc)})", path)
        return None
    except (json.JSONDecodeError, RecursionError) as exc:
        result.add(ERROR, "corrupted_report", f"invalid JSON ({_label(exc)})", path)
        return None
    if not isinstance(data, dict):
        result.add(ERROR, "invalid_report", "report must be a JSON object", path)
        return None
    run_id = data.get("run_id") if isinstance(data.get("run_id"), str) else None
    try:
        report = RunReport.from_dict(data)
    except RecursionError as exc:
        result.add(ERROR, "corrupted_report", f"report is {_label(exc)}", path, run_id)
        return None
    except TypeError as exc:
        result.add(ERROR, "invalid_fields", f"missing, unknown or mistyped fields ({_label(exc)})", path, run_id)
        return None
    except Exception as exc:  # noqa: BLE001 - never let one bad file stop validation
        result.add(ERROR, "invalid_report", f"rejected by the shared report contract ({_label(exc)})", path, run_id)
        return None
    for name in ("run_id", "suite_id", "case_id", "provider"):
        value = getattr(report, name)
        if not isinstance(value, str) or not value.strip():
            result.add(ERROR, "invalid_fields", f"{name} must be a non-empty string", path, run_id)
            return None
    if report.model is not None and not isinstance(report.model, str):
        result.add(ERROR, "invalid_fields", "model must be a string or null", path, run_id)
        return None
    for name in ("timing", "human_effort", "usage"):
        if not isinstance(getattr(report, name), dict):
            result.add(ERROR, "invalid_fields", f"{name} must be an object", path, run_id)
            return None
    if data.get("overall_status") is None:
        result.add(WARNING, "no_overall_status",
                   "report has no stored overall_status to cross-check", path, report.run_id)
    return report


def check_report_location(report: RunReport, path: Path, result: ValidationResult) -> None:
    """Runner layout is .../<run_id>/<arm>/<suite>/<case>/run_report.json."""
    parts = path.parent.parts
    if len(parts) >= 2 and (parts[-1] != report.case_id or parts[-2] != report.suite_id):
        result.add(WARNING, "path_mismatch",
                   "report folder names do not match its suite_id/case_id", path, report.run_id)


# ------------------------------------------------------------------- trials

def load_trials(path: Path, result: ValidationResult) -> list[tuple[int, dict]]:
    trials: list[tuple[int, dict]] = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for number, line in enumerate(fh, 1):   # splits on newline only
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except (json.JSONDecodeError, RecursionError) as exc:
                    result.add(ERROR, "corrupted_trial", f"line {number}: invalid JSON ({_label(exc)})", path)
                    continue
                if not isinstance(record, dict):
                    result.add(ERROR, "invalid_trial", f"line {number}: record must be a JSON object", path)
                    continue
                trials.append((number, record))
    except (OSError, UnicodeDecodeError) as exc:
        result.add(ERROR, "unreadable_trials", f"cannot read trials file ({_label(exc)})", path)
    return trials


def check_trial(number: int, rec: dict, path: Path, result: ValidationResult) -> bool:
    """Field and type checks for one trial record; returns False if unusable."""
    ok = True
    rid = rec.get("run_id")

    def bad(msg: str) -> None:
        nonlocal ok
        result.add(ERROR, "invalid_trial", f"line {number}: {msg}", path, rid)
        ok = False

    for name in TRIAL_REQUIRED:
        value = rec.get(name)
        if not isinstance(value, str) or not value.strip():
            bad(f"{name} is missing or not a non-empty string")
    if isinstance(rec.get("arm"), str) and rec["arm"] not in ARMS:
        bad(f"arm must be one of {ARMS}")
    state = rec.get("trial_state")
    if isinstance(state, str) and state not in TRIAL_STATES:
        bad(f"trial_state must be one of {TRIAL_STATES}")
    if "repetition" in rec and (type(rec["repetition"]) is not int or rec["repetition"] < 1):
        bad("repetition must be an integer >= 1")
    for name in ("actual_model", "setup_status", "agent_status"):
        if rec.get(name) is not None and not isinstance(rec[name], str):
            bad(f"{name} must be a string or null")
    if state == "reported":
        if rec.get("overall_status") not in STATUSES:
            bad(f"a reported trial needs overall_status in {STATUSES} (other words are not converted)")
        if not isinstance(rec.get("report_path"), str) or not rec["report_path"].strip():
            result.add(ERROR, "missing_evidence",
                       f"line {number}: reported trial has no report_path, so its status has no evidence",
                       path, rid)
            ok = False
    elif state == "error":
        if rec.get("overall_status") is not None or rec.get("report_path") is not None:
            bad("an error trial must have null overall_status and report_path")
    return ok


def compare_trial_to_report(rec: dict, report: RunReport, trials_path: Path, result: ValidationResult) -> None:
    for name in TRIAL_COMPARED:
        if rec.get(name) != getattr(report, name):
            result.add(ERROR, "trial_report_mismatch",
                       f"trial {name} does not match its report", trials_path, report.run_id)
    if rec.get("overall_status") != report.overall_status:
        result.add(ERROR, "trial_report_mismatch",
                   f"trial overall_status {_safe(rec.get('overall_status'))} does not match the report's "
                   f"{report.overall_status}", trials_path, report.run_id)
    if rec.get("actual_model") is not None and rec["actual_model"] != report.model:
        result.add(ERROR, "trial_report_mismatch", "trial actual_model does not match its report",
                   trials_path, report.run_id)
    for name in ("setup_status", "agent_status"):
        if rec.get(name) is not None and rec[name] != getattr(report, name):
            result.add(ERROR, "trial_report_mismatch", f"trial {name} does not match its report",
                       trials_path, report.run_id)


# ----------------------------------------------------------- configuration

def load_config(path: Path, result: ValidationResult) -> dict | None:
    """benchmark_runner's config.json: planned suites, cases, arms, trials."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        result.add(ERROR, "invalid_config", f"cannot read benchmark config ({_label(exc)})", path)
        return None
    sc = cfg.get("suite_cases") if isinstance(cfg, dict) else None
    arms = cfg.get("arms") if isinstance(cfg, dict) else None
    per_arm = cfg.get("trials_per_arm") if isinstance(cfg, dict) else None
    ok = (isinstance(sc, dict) and sc and all(isinstance(v, list) and v and all(isinstance(c, str) for c in v)
                                              for v in sc.values())
          and isinstance(arms, list) and arms and all(a in ARMS for a in arms)
          and type(per_arm) is int and per_arm >= 1)
    if not ok:
        result.add(ERROR, "invalid_config", "config needs suite_cases, arms and trials_per_arm", path)
        return None
    return cfg


def check_against_config(records: list[dict], cfg: dict, trials_path: Path, result: ValidationResult) -> None:
    planned = {(s, c, a) for s, cases in cfg["suite_cases"].items() for c in cases for a in cfg["arms"]}
    per_arm = cfg["trials_per_arm"]
    attempted: Counter = Counter()
    reported: Counter = Counter()
    reps: defaultdict = defaultdict(set)
    for r in records:
        cell = (r["suite_id"], r["case_id"], r["arm"])
        if cell not in planned:
            result.add(ERROR, "unplanned_trial",
                       f"{_safe(r['suite_id'])}/{_safe(r['case_id'])} arm={_safe(r['arm'])} is not in the "
                       "benchmark config", trials_path, r["run_id"])
            continue
        if cfg.get("provider") and r["provider"] != cfg["provider"]:
            result.add(ERROR, "unplanned_trial", "trial provider differs from the benchmark config",
                       trials_path, r["run_id"])
        attempted[cell] += 1
        if r["trial_state"] == "reported":
            reported[cell] += 1
        if "repetition" in r:
            if r["repetition"] in reps[cell]:
                result.add(ERROR, "duplicate_repetition",
                           f"repetition {r['repetition']} appears twice for one planned cell",
                           trials_path, r["run_id"])
            reps[cell].add(r["repetition"])
    for cell in sorted(planned):
        suite, case, arm = (_safe(x) for x in cell)
        n = attempted[cell]
        if n == 0:
            result.add(ERROR, "missing_planned_trials",
                       f"{suite}/{case} arm={arm}: planned {per_arm} trial(s), none recorded", trials_path)
        elif n < per_arm:
            result.add(ERROR, "incomplete_config",
                       f"{suite}/{case} arm={arm}: {n} of {per_arm} planned trial(s) recorded", trials_path)
        elif n > per_arm:
            result.add(ERROR, "extra_trials",
                       f"{suite}/{case} arm={arm}: {n} trials recorded, {per_arm} planned", trials_path)
        if n and reported[cell] < n:
            result.add(WARNING, "trial_errors",
                       f"{suite}/{case} arm={arm}: {n - reported[cell]} of {n} trial(s) ended in a runner "
                       "error and have no result", trials_path)


def check_completion(path: Path, n_records: int, cfg: dict | None, result: ValidationResult) -> None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            comp = json.load(fh)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        result.add(ERROR, "invalid_completion", f"cannot read completion.json ({_label(exc)})", path)
        return
    if not isinstance(comp, dict):
        result.add(ERROR, "invalid_completion", "completion.json must be a JSON object", path)
        return
    if comp.get("attempted_trials") != n_records:
        result.add(ERROR, "completion_mismatch",
                   f"completion.json says {_safe(str(comp.get('attempted_trials')))} attempted trial(s) but the "
                   f"index has {n_records}", path)
    if cfg is not None and cfg.get("planned_trials") not in (None, comp.get("planned_trials")):
        result.add(ERROR, "completion_mismatch", "completion.json planned_trials differs from the config", path)
    if comp.get("completion_state") == "completed_with_errors":
        result.add(WARNING, "completed_with_errors", "benchmark finished with runner errors", path)


def check_configuration(rows: list[dict], result: ValidationResult, *,
                        expected_trials: int | None, require_both_arms: bool) -> None:
    """No-config fallback. rows: reported trials with suite_id, case_id, arm, provider, model."""
    cells: Counter = Counter()
    arms_by_case: dict[tuple, set] = defaultdict(set)
    for r in rows:
        cells[(r["suite_id"], r["case_id"], r["arm"], r["provider"], r.get("model") or "")] += 1
        arms_by_case[(r["suite_id"], r["case_id"], r["provider"], r.get("model") or "")].add(r["arm"])
        if not r.get("model"):
            result.add(WARNING, "missing_model",
                       f"{_safe(r['suite_id'])}/{_safe(r['case_id'])} has no model recorded; runs cannot be "
                       "reproduced or compared by model", run_id=r.get("run_id"))
    if require_both_arms:
        for key, arms in sorted(arms_by_case.items()):
            missing = [a for a in ARMS if a not in arms]
            if missing:
                result.add(ERROR, "incomplete_config",
                           f"{_safe(key[0])}/{_safe(key[1])} (provider {_safe(key[2])}) has no "
                           f"{', '.join(missing)} runs, so skill vs no_skill cannot be compared")
    if expected_trials is not None:
        for (suite, case, arm, provider, model), n in sorted(cells.items()):
            if n < expected_trials:
                result.add(ERROR, "incomplete_config",
                           f"{_safe(suite)}/{_safe(case)} arm={arm} provider={_safe(provider)} "
                           f"model={_safe(model) if model else '-'}: {n} trial(s), expected {expected_trials}")
    elif len(set(cells.values())) > 1:
        result.add(WARNING, "uneven_trials",
                   "experiment cells have different numbers of trials; pass --expected-trials to enforce a count")


# ---------------------------------------------------------------- baselines

def _is_true(value: str) -> bool:
    return str(value).strip().lower() in ("true", "1", "yes", "y")


def _is_false(value: str) -> bool:
    return str(value).strip().lower() in ("", "false", "0", "no", "n")


def _valid_date(text: str) -> bool:
    text = text.strip()
    for parse in (date.fromisoformat, datetime.fromisoformat):
        try:
            parse(text)
            return True
        except ValueError:
            continue
    return False


def validate_baselines(path: Path, result: ValidationResult) -> dict[str, int]:
    counts = {"baseline_rows": 0, "baseline_synthetic_skipped": 0}
    try:
        with open(path, "r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            header = tuple(reader.fieldnames or ())
            if header != BASELINE_COLUMNS:
                result.add(ERROR, "baseline_columns",
                           f"columns must be exactly: {', '.join(BASELINE_COLUMNS)}", path)
                return counts
            rows = list(reader)
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        result.add(ERROR, "unreadable_baselines", f"cannot read baselines ({_label(exc)})", path)
        return counts
    for number, row in enumerate(rows, 2):
        if None in row or any(v is None for v in row.values()):
            result.add(ERROR, "baseline_row", f"row {number}: wrong number of columns", path)
            continue
        flag = row["is_synthetic"]
        if _is_true(flag):
            counts["baseline_synthetic_skipped"] += 1
            continue
        if not _is_false(flag):
            result.add(ERROR, "baseline_row", f"row {number}: is_synthetic must be true or false", path)
            continue
        counts["baseline_rows"] += 1
        for name in ("suite_id", "case_id", "evaluator_id"):
            if not row[name].strip():
                result.add(ERROR, "baseline_row", f"row {number}: {name} is required", path)
        if not _valid_date(row["measured_on"]):
            result.add(ERROR, "baseline_row", f"row {number}: measured_on must be a date like 2026-11-30", path)
        if row["completion_status"] not in BASELINE_STATUSES:
            result.add(ERROR, "baseline_row",
                       f"row {number}: completion_status must be one of {BASELINE_STATUSES}", path)
        for name, kind in (("execution_time_seconds", float), ("manual_intervention_count", int)):
            try:
                value = kind(row[name])
                if value < 0 or (kind is float and not math.isfinite(value)):
                    raise ValueError
            except ValueError:
                result.add(ERROR, "baseline_row", f"row {number}: {name} must be a finite, non-negative number", path)
    return counts


# --------------------------------------------------------------------- main

def _resolve(trials_path: Path, value: str) -> Path:
    p = Path(value)
    return p if p.is_absolute() else trials_path.parent / p


def validate(reports: Path | None = None, trials: Path | None = None,
             baselines: Path | None = None, *, config: Path | None = None,
             expected_trials: int | None = None, require_both_arms: bool = False) -> ValidationResult:
    result = ValidationResult()
    loaded: dict[str, RunReport] = {}
    report_paths: dict[Path, RunReport] = {}
    seen_report_ids: dict[str, Path] = {}

    if reports is not None:
        for p in find_reports(reports, result):
            rep = load_report(p, result)
            if rep is None:
                continue
            check_report_location(rep, p, result)
            if rep.run_id in seen_report_ids:
                result.add(ERROR, "duplicate_run_id",
                           f"run_id also used by {seen_report_ids[rep.run_id]}", p, rep.run_id)
                continue
            seen_report_ids[rep.run_id] = p
            loaded[rep.run_id] = rep
            report_paths[p.resolve()] = rep
        if not seen_report_ids and not result.errors:
            result.add(ERROR, "no_reports", f"no {REPORT_NAME} files found under the reports directory", reports)

    model_rows: list[dict] = []
    if trials is not None:
        seen_trial_ids: dict[str, int] = {}
        records: list[dict] = []
        for number, rec in load_trials(trials, result):
            if not check_trial(number, rec, trials, result):
                continue
            rid = rec["run_id"]
            if rid in seen_trial_ids:
                result.add(ERROR, "duplicate_run_id",
                           f"line {number}: run_id also used on line {seen_trial_ids[rid]}", trials, rid)
                continue
            seen_trial_ids[rid] = number
            records.append(rec)
            if rec["trial_state"] == "error":
                result.counts["trial_errors"] = result.counts.get("trial_errors", 0) + 1
                result.add(WARNING, "trial_error",
                           f"line {number}: runner error ({_safe(rec.get('error_type'))}), no result", trials, rid)
                continue
            rp = _resolve(trials, rec["report_path"])
            if rp.is_symlink():
                result.add(ERROR, "symlinked_report", "referenced report is a symlink; not followed", rp, rid)
                continue
            if not rp.exists():
                result.add(ERROR, "missing_report", f"line {number}: referenced report does not exist", rp, rid)
                continue
            report = report_paths.get(rp.resolve()) or load_report(rp, result)
            if report is None:
                continue
            compare_trial_to_report(rec, report, trials, result)
            model_rows.append({**rec, "model": report.model})
        if reports is not None:
            for rid, p in seen_report_ids.items():
                if rid not in seen_trial_ids:
                    result.add(WARNING, "orphan_report", "report has no matching trial record", p, rid)
        result.counts["trials"] = len(seen_trial_ids)

        cfg_path = config or (trials.parent / "config.json" if (trials.parent / "config.json").is_file() else None)
        cfg = load_config(cfg_path, result) if cfg_path else None
        if cfg is not None:
            check_against_config(records, cfg, trials, result)
            for r in model_rows:
                if not r.get("model"):
                    result.add(WARNING, "missing_model", "run has no model recorded", run_id=r["run_id"])
        elif cfg_path is None:
            result.add(WARNING, "no_config",
                       "no benchmark config.json found, so a planned case that never ran cannot be detected; "
                       "pass --config to check this", trials)
            check_configuration(model_rows, result, expected_trials=expected_trials,
                                require_both_arms=require_both_arms)
        comp = trials.parent / "completion.json"
        if comp.is_file():
            check_completion(comp, len(records), cfg, result)
        elif cfg is not None:
            result.add(WARNING, "no_completion_marker",
                       "no completion.json next to the trials file; the benchmark may have been interrupted", trials)
    elif reports is not None and loaded:
        check_configuration(
            [{"run_id": r.run_id, "suite_id": r.suite_id, "case_id": r.case_id, "arm": r.arm,
              "provider": r.provider, "model": r.model} for r in loaded.values()],
            result, expected_trials=expected_trials, require_both_arms=require_both_arms)

    result.counts["reports"] = len(seen_report_ids)
    if baselines is not None:
        result.counts.update(validate_baselines(baselines, result))
    return result


def render_text(result: ValidationResult) -> str:
    lines = [f"validate_results: {'OK' if not result.errors else 'INVALID'} "
             f"({len(result.errors)} error(s), {len(result.warnings)} warning(s))"]
    lines.append("counts: " + (", ".join(f"{k}={v}" for k, v in sorted(result.counts.items())) or "none"))
    for f in result.findings:
        where = f" [{f.path}]" if f.path else ""
        rid = f" run_id={f.run_id}" if f.run_id else ""
        lines.append(f"{f.level.upper():7} {f.code}{rid}: {f.message}{where}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate Kerberator benchmark results (read-only).")
    parser.add_argument("--reports", type=Path, help="directory containing run_report.json files")
    parser.add_argument("--trials", type=Path, help="trials.jsonl written by benchmark_runner.py")
    parser.add_argument("--config", type=Path, help="benchmark config.json (default: next to --trials)")
    parser.add_argument("--baselines", type=Path, help="human_baselines.csv to check")
    parser.add_argument("--expected-trials", type=int, help="without a config: minimum trials per cell")
    parser.add_argument("--require-both-arms", action="store_true",
                        help="without a config: every case needs skill and no_skill runs")
    parser.add_argument("--strict", action="store_true", help="treat warnings as errors for the exit code")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    parser.add_argument("--output", type=Path, help="write findings to a NEW file (never overwrites)")
    args = parser.parse_args(argv)

    if not (args.reports or args.trials or args.baselines):
        parser.error("give at least one of --reports, --trials, --baselines")
    if args.config and not args.trials:
        parser.error("--config needs --trials")
    if args.expected_trials is not None and args.expected_trials < 1:
        parser.error("--expected-trials must be >= 1")
    if args.reports is not None and not args.reports.is_dir():
        print(f"error: --reports is not a directory: {args.reports}", file=sys.stderr)
        return 3
    for label, p in (("--trials", args.trials), ("--baselines", args.baselines), ("--config", args.config)):
        if p is not None and not p.is_file():
            print(f"error: {label} is not a file: {p}", file=sys.stderr)
            return 3

    result = validate(args.reports, args.trials, args.baselines, config=args.config,
                      expected_trials=args.expected_trials, require_both_arms=args.require_both_arms)
    text = json.dumps(result.to_dict(), indent=2, sort_keys=True) + "\n" if args.json else render_text(result)
    if args.output:
        try:
            fd = os.open(str(args.output), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except OSError as exc:
            print(f"error: cannot create output file ({_label(exc)})", file=sys.stderr)
            return 3
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
    else:
        sys.stdout.write(text)
    if result.errors or (args.strict and result.warnings):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
