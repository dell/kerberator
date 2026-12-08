#!/usr/bin/env python3
"""Read-only comparison of Kerberator repeated-trial evaluation reports.

Consumes the *actual* benchmark_runner.py output layout:
    <artifact_dir>/benchmarks/<benchmark_id>/{config.json,trials.jsonl}
    <artifact_dir>/<run_id>/<arm>/<suite>/<case>/run_report.json

Never runs an agent, touches Kubernetes, or decides a new evaluation verdict.
Authoritative PASS/FAIL/INCONCLUSIVE outcomes come from RunReport.from_dict().
Infrastructure and missing-report cases are kept separate from scored outcomes.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import math
import os
from pathlib import Path
import re
import statistics
import sys
from typing import Any, Mapping

# Also support `python .claude/skill-tests/benchmarks/compare.py ...` from repo root.
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from grading.results import RunReport  # noqa: E402

_STATUSES = ("PASS", "FAIL", "INCONCLUSIVE")
_CLASSIFICATIONS = {"graded_pass", "graded_fail", "graded_inconclusive",
                    "setup_or_infrastructure_unavailable", "infrastructure_error",
                    "adapter_error", "agent_timeout", "agent_execution_error"}
_UNRELIABLE_CLASSIFICATIONS = {"infrastructure_error", "adapter_error",
                               "setup_or_infrastructure_unavailable"}
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
_METRICS: dict[str, tuple[str, ...]] = {
    "total_ms": ("timing", "total_ms"),
    "agent_ms": ("timing", "agent_ms"),
    "input_tokens": ("usage", "input_tokens"),
    "output_tokens": ("usage", "output_tokens"),
    "total_tokens": ("usage", "total_tokens"),
    "cost_usd": ("usage", "cost_usd"),
    "tool_calls": ("usage", "tool_calls"),  # attempted calls; complete traces only
    "tool_calls_attempted": ("usage", "tool_calls_attempted"),
    "tool_calls_executed": ("usage", "tool_calls_executed"),
    "tool_calls_denied": ("usage", "tool_calls_denied"),
    "tool_calls_not_executed": ("usage", "tool_calls_not_executed"),
    "tool_calls_unknown": ("usage", "tool_calls_unknown"),
    "approval_requests": ("human_effort", "approval_requests"),
    "approval_decisions": ("human_effort", "approval_decisions"),
    "estimated_human_seconds": ("human_effort", "collector_metrics", "modeled_seconds"),
    "interventions": ("human_effort", "collector_metrics", "interventions"),
}


class ComparisonError(ValueError):
    """Invalid benchmark index, configuration, or output destination."""


def _id(value: Any, field: str) -> str:
    if not isinstance(value, str) or value in (".", "..") or not _SAFE_ID.fullmatch(value):
        raise ComparisonError(f"invalid {field}")
    return value


def _read_json_file(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise ComparisonError("missing or symlinked input file")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ComparisonError("invalid JSON input") from exc
    if not isinstance(data, dict):
        raise ComparisonError("expected a JSON object")
    return data


def _load_config(index: Path) -> tuple[dict[str, Any], Path]:
    """Validate runner's config snapshot and infer trusted artifact root."""
    if index.name != "trials.jsonl" or index.is_symlink() or not index.is_file():
        raise ComparisonError("expected a regular trials.jsonl file")
    if index.parent.is_symlink() or index.parent.parent.is_symlink():
        raise ComparisonError("symlinked benchmark directories are not supported")
    if index.parent.parent.name != "benchmarks":
        raise ComparisonError("trials.jsonl must be under benchmarks/<benchmark_id>/")
    cfg = _read_json_file(index.parent / "config.json")
    benchmark_id = _id(cfg.get("benchmark_id"), "benchmark_id")
    if index.parent.name != benchmark_id:
        raise ComparisonError("benchmark directory and configuration ID mismatch")
    if cfg.get("schema_version") != "1.0":
        raise ComparisonError("unsupported benchmark config schema_version")
    _id(cfg.get("provider"), "provider")
    if cfg.get("model") is not None and (not isinstance(cfg["model"], str) or not cfg["model"].strip()):
        raise ComparisonError("invalid model")
    arms = cfg.get("arms")
    if not isinstance(arms, list) or not arms or len(set(map(str, arms))) != len(arms) or any(a not in ("skill", "no_skill") for a in arms):
        raise ComparisonError("invalid arms")
    repetitions = cfg.get("trials_per_arm")
    if type(repetitions) is not int or repetitions < 1:
        raise ComparisonError("invalid trials_per_arm")
    cases = cfg.get("suite_cases")
    if not isinstance(cases, dict) or not cases:
        raise ComparisonError("invalid suite_cases")
    for suite, case_ids in cases.items():
        _id(suite, "suite_id")
        if not isinstance(case_ids, list) or not case_ids or len(set(map(str, case_ids))) != len(case_ids):
            raise ComparisonError("invalid case list")
        for case in case_ids:
            _id(case, "case_id")
    calculated = sum(len(v) for v in cases.values()) * len(arms) * repetitions
    if cfg.get("planned_trials") != calculated or type(cfg["planned_trials"]) is not int:
        raise ComparisonError("config planned_trials does not match schedule")
    return cfg, index.parent.parent.parent.resolve()


def _load_completion(index: Path, cfg: Mapping[str, Any]) -> dict[str, Any]:
    """Keep legacy indexes readable, but never claim they were verified complete."""
    path = index.parent / "completion.json"
    if path.is_symlink():
        raise ComparisonError("completion metadata must not be a symlink")
    if not path.exists():
        return {
            "metadata_present": False,
            "completion_state": "unverified_legacy_or_interrupted",
        }
    metadata = _read_json_file(path)
    state = metadata.get("completion_state")
    planned = metadata.get("planned_trials")
    attempted = metadata.get("attempted_trials")
    reports = metadata.get("report_count")
    errors = metadata.get("error_count")
    if (metadata.get("schema_version") != "1.0" or
            metadata.get("benchmark_id") != cfg["benchmark_id"] or
            state not in {"completed", "completed_with_errors"} or
            planned != cfg["planned_trials"] or type(planned) is not int or
            type(attempted) is not int or attempted != planned or
            type(reports) is not int or reports < 0 or
            type(errors) is not int or errors < 0 or reports + errors != attempted or
            (state == "completed" and errors != 0) or
            (state == "completed_with_errors" and errors == 0)):
        raise ComparisonError("invalid or inconsistent completion metadata")
    return {
        "metadata_present": True,
        "completion_state": state,
        "planned_trials": planned,
        "attempted_trials": attempted,
        "report_count": reports,
        "error_count": errors,
    }


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) and result >= 0 else None


def _get_metric(report: RunReport, path: tuple[str, ...]) -> float | None:
    value: Any = report
    for segment in path:
        if isinstance(value, Mapping):
            value = value.get(segment)
        else:
            value = getattr(value, segment, None)
        if value is None:
            return None
    return _num(value)


def _stats(values: list[float], planned: int) -> dict[str, Any]:
    if not values:
        return {"available_n": 0, "missing_n": planned, "mean": None, "median": None,
                "min": None, "max": None}
    return {"available_n": len(values), "missing_n": planned - len(values),
            "mean": round(statistics.fmean(values), 4),
            "median": round(statistics.median(values), 4),
            "min": min(values), "max": max(values)}


def _rate(numerator: int, denominator: int) -> dict[str, Any]:
    return {"numerator": numerator, "denominator": denominator,
            "rate": round(numerator / denominator, 6) if denominator else None}


def _group_key(suite: str, case: str, provider: str, model: str | None, arm: str) -> tuple[str, str, str, str | None, str]:
    return suite, case, provider, model, arm


def _report_for_record(record: dict[str, Any], root: Path) -> RunReport:
    """Allow only the exact report path expected for that trial, no symlinks."""
    path_value = record.get("report_path")
    if not isinstance(path_value, str):
        raise ComparisonError("missing report_path")
    actual = Path(path_value)
    if not actual.is_absolute() or actual.is_symlink():
        raise ComparisonError("report must be an absolute nonsymlink path")
    expected = (root / record["run_id"] / record["arm"] / record["suite_id"] /
                record["case_id"] / "run_report.json")
    if actual.resolve() != expected.resolve() or not expected.resolve().is_relative_to(root):
        raise ComparisonError("report path does not match trial identity or artifact root")
    report = RunReport.from_dict(_read_json_file(actual))
    fields = ("run_id", "suite_id", "case_id", "provider", "arm")
    if any(getattr(report, field) != record.get(field) for field in fields):
        raise ComparisonError("saved RunReport identity mismatch")
    if report.overall_status != record.get("overall_status"):
        raise ComparisonError("index outcome does not match authoritative RunReport")
    if record.get("actual_model") != report.model:
        raise ComparisonError("index model does not match authoritative RunReport")
    return report


def compare_trials(index_path: str | Path) -> dict[str, Any]:
    """Aggregate a benchmark run without writing files or re-running trials.

    Rates use explicitly identified denominators. Invalid reports, missing trial
    rows and infrastructure errors are retained as unavailable observations,
    never treated as agent FAILs or silently removed from planned counts.
    """
    index = Path(index_path)
    cfg, root = _load_config(index)
    completion = _load_completion(index, cfg)
    groups: dict[tuple, dict[str, Any]] = {}
    slots: set[tuple[str, str, str, int]] = set()
    seen_ids: set[str] = set()
    issues: list[dict[str, Any]] = []
    repetitions = cfg["trials_per_arm"]

    for suite in sorted(cfg["suite_cases"]):
        for case in sorted(cfg["suite_cases"][suite]):
            for arm in cfg["arms"]:
                key = _group_key(suite, case, cfg["provider"], cfg["model"], arm)
                groups[key] = {
                    "suite_id": suite, "case_id": case, "provider": cfg["provider"],
                    "requested_model": cfg["model"], "arm": arm,
                    "planned_trials": repetitions, "indexed_trials": 0,
                    "reported_trials": 0, "infrastructure_errors": 0,
                    "invalid_reports": 0,
                    "status_counts": Counter({s: 0 for s in _STATUSES}),
                    "classifications": Counter(), "model_values": set(),
                    "metric_values": {metric: [] for metric in _METRICS},
                }

    with index.open("r", encoding="utf-8") as stream:
        for line_num, line in enumerate(stream, 1):
            if not line.strip():
                issues.append({"line": line_num, "issue": "blank_index_line"})
                continue
            try:
                rec = json.loads(line)
            except (ValueError, TypeError):
                issues.append({"line": line_num, "issue": "malformed_index_json"})
                continue
            if not isinstance(rec, dict):
                issues.append({"line": line_num, "issue": "non_object_index_entry"})
                continue
            try:
                run_id = _id(rec.get("run_id"), "run_id")
                rec_suite = _id(rec.get("suite_id"), "suite_id")
                case = _id(rec.get("case_id"), "case_id")
                arm = rec.get("arm")
                repeat = rec.get("repetition")
                if (rec.get("schema_version") != "1.0" or
                    rec.get("benchmark_id") != cfg["benchmark_id"] or
                    rec.get("provider") != cfg["provider"] or
                    rec.get("requested_model") != cfg["model"] or
                    rec_suite not in cfg["suite_cases"] or case not in cfg["suite_cases"][rec_suite] or
                    arm not in cfg["arms"] or type(repeat) is not int or not 1 <= repeat <= repetitions):
                    raise ComparisonError("trial metadata outside benchmark schedule")
                slot = (rec_suite, case, arm, repeat)
                if run_id in seen_ids or slot in slots:
                    raise ComparisonError("duplicate run ID or trial slot")
                seen_ids.add(run_id)
                slots.add(slot)
            except (ComparisonError, TypeError, KeyError) as exc:
                issues.append({"line": line_num, "issue": "invalid_or_duplicate_trial_metadata"})
                continue
            group = groups[_group_key(rec_suite, case, cfg["provider"], cfg["model"], arm)]
            group["indexed_trials"] += 1
            if rec.get("trial_state") == "error":
                group["infrastructure_errors"] += 1
                group["classifications"]["infrastructure_error"] += 1
                continue
            if rec.get("trial_state") != "reported":
                group["invalid_reports"] += 1
                issues.append({"line": line_num, "issue": "unknown_trial_state"})
                continue
            try:
                report = _report_for_record(rec, root)
            except (OSError, ValueError, TypeError, KeyError):
                group["invalid_reports"] += 1
                issues.append({"line": line_num, "issue": "invalid_or_missing_run_report"})
                continue
            group["reported_trials"] += 1
            group["status_counts"][report.overall_status] += 1
            classification = rec.get("classification")
            if classification not in _CLASSIFICATIONS:
                group["invalid_reports"] += 1
                group["reported_trials"] -= 1
                group["status_counts"][report.overall_status] -= 1
                issues.append({"line": line_num, "issue": "invalid_trial_classification"})
                continue
            group["classifications"][classification] += 1
            if report.model is not None:
                group["model_values"].add(report.model)
            for metric, parts in _METRICS.items():
                val = _get_metric(report, parts)
                if val is not None:
                    group["metric_values"][metric].append(val)

    output_groups = []
    for key, g in sorted(groups.items(), key=lambda t: tuple("" if x is None else str(x) for x in t[0])):
        planned = g["planned_trials"]
        successes, failures = g["status_counts"]["PASS"], g["status_counts"]["FAIL"]
        output_groups.append({
            "suite_id": g["suite_id"], "case_id": g["case_id"],
            "provider": g["provider"], "requested_model": g["requested_model"],
            "arm": g["arm"], "actual_models_observed": sorted(g["model_values"]),
            "planned_trials": planned, "indexed_trials": g["indexed_trials"],
            "reported_trials": g["reported_trials"],
            "not_indexed": planned - g["indexed_trials"],
            "unavailable_trials": planned - g["reported_trials"],
            "infrastructure_errors": g["infrastructure_errors"],
            "invalid_reports": g["invalid_reports"],
            "status_counts": dict(g["status_counts"]),
            "classifications": dict(g["classifications"]),
            "rates": {
                "pass_all_planned": _rate(successes, planned),
                "pass_all_reported": _rate(successes, g["reported_trials"]),
                "pass_conclusive": _rate(successes, successes + failures),
            },
            "metrics": {name: _stats(vals, planned) for name, vals in g["metric_values"].items()},
        })

    comparisons = []
    by_key = {(g["suite_id"], g["case_id"], g["provider"], g["requested_model"], g["arm"]): g for g in output_groups}
    for suite in sorted(cfg["suite_cases"]):
        for case in sorted(cfg["suite_cases"][suite]):
            skill = by_key.get((suite, case, cfg["provider"], cfg["model"], "skill"))
            no_skill = by_key.get((suite, case, cfg["provider"], cfg["model"], "no_skill"))
            reasons = []
            if skill is None or no_skill is None:
                reasons.append("missing_experimental_arm")
            else:
                if skill["planned_trials"] != no_skill["planned_trials"]:
                    reasons.append("unbalanced_planned_trials")
                if skill["reported_trials"] != no_skill["reported_trials"]:
                    reasons.append("unbalanced_reported_trials")
                if any(g["reported_trials"] != g["planned_trials"] for g in (skill, no_skill)):
                    reasons.append("incomplete_trial_coverage")
                if any(g["infrastructure_errors"] or g["invalid_reports"] for g in (skill, no_skill)):
                    reasons.append("missing_or_invalid_evaluation")
                if any(any(g["classifications"].get(k, 0) for k in _UNRELIABLE_CLASSIFICATIONS)
                       for g in (skill, no_skill)):
                    reasons.append("infrastructure_classified_evaluation")
                models_a = skill["actual_models_observed"]
                models_b = no_skill["actual_models_observed"]
                if len(models_a) != 1 or len(models_b) != 1:
                    reasons.append("model_unverified_or_mixed")
                elif models_a != models_b:
                    reasons.append("model_mismatch")
                elif cfg["model"] is not None and models_a[0] != cfg["model"]:
                    reasons.append("actual_model_differs_from_requested")
            comparable = not reasons
            delta = None
            if comparable:
                delta = round(100 * (skill["rates"]["pass_all_planned"]["rate"] -
                                     no_skill["rates"]["pass_all_planned"]["rate"]), 2)
            comparisons.append({
                "suite_id": suite, "case_id": case, "provider": cfg["provider"],
                "requested_model": cfg["model"],
                "comparable": comparable, "reasons": reasons,
                "skill_reported": skill["reported_trials"] if skill else 0,
                "no_skill_reported": no_skill["reported_trials"] if no_skill else 0,
                "skill_minus_no_skill_pass_percentage_points": delta,
            })

    totals = Counter()
    for g in output_groups:
        for status in _STATUSES:
            totals[status] += g["status_counts"][status]
        totals["reported_trials"] += g["reported_trials"]
        totals["infrastructure_errors"] += g["infrastructure_errors"]
        totals["invalid_reports"] += g["invalid_reports"]
        totals["not_indexed"] += g["not_indexed"]

    return {
        "schema_version": "1.0", "benchmark_id": cfg["benchmark_id"],
        "execution_mode": cfg.get("execution_mode"),
        "completion": completion,
        "provider": cfg["provider"], "requested_model": cfg["model"],
        "planned_trials": cfg["planned_trials"],
        "totals": {**{s: totals[s] for s in _STATUSES},
                   "reported_trials": totals["reported_trials"],
                   "unavailable_trials": cfg["planned_trials"] - totals["reported_trials"],
                   "infrastructure_errors": totals["infrastructure_errors"],
                   "invalid_reports": totals["invalid_reports"], "not_indexed": totals["not_indexed"],
                   "index_issues": len(issues)},
        "groups": output_groups,
        "arm_comparisons": comparisons,
        "index_issues": issues,
        "synthetic": cfg.get("execution_mode") == "fixture",
    }


def _md(value: Any) -> str:
    """Escape identifiers from data before inserting them into Markdown."""
    return str(value).replace("\\", "\\\\").replace("|", "\\|").replace("`", "\\`").replace("\n", " ").replace("\r", " ").replace("<", "&lt;").replace(">", "&gt;")


def markdown_summary(summary: Mapping[str, Any]) -> str:
    """Report-ready text, with denominators and missing-data disclosure."""
    totals = summary["totals"]
    lines = ["# Kerberator benchmark comparison", "",
             f"Benchmark: `{_md(summary['benchmark_id'])}`",
             f"Mode: `{_md(summary['execution_mode'])}`" + (" (synthetic fixture results)" if summary["synthetic"] else ""), "",
             f"Completion: **{_md(summary['completion']['completion_state'])}** "
             "(legacy indexes without metadata may also be interrupted).",
             f"Planned: **{summary['planned_trials']}**; validated reports: **{totals['reported_trials']}**; unavailable: **{totals['unavailable_trials']}**.",
             f"PASS: **{totals['PASS']}**, FAIL: **{totals['FAIL']}**, INCONCLUSIVE: **{totals['INCONCLUSIVE']}**.",
             f"Infrastructure-error trials: **{totals['infrastructure_errors']}**; invalid reports: **{totals['invalid_reports']}**; missing index entries: **{totals['not_indexed']}**.",
             "", "## Trial groups", "",
             "| Suite / case | Provider | Model | Arm | PASS / planned | FAIL | INC | Unavailable | Mean total ms (n) |",
             "|---|---|---|---|---:|---:|---:|---:|---:|"]
    for g in summary["groups"]:
        t = g["metrics"]["total_ms"]
        timing = (f"{t['mean']:.2f} ({t['available_n']})" if t["mean"] is not None else "N/A (0)")
        lines.append("| " + " | ".join([
            _md(g["suite_id"] + " / " + g["case_id"]), _md(g["provider"]),
            _md(g["requested_model"] or "not specified"), _md(g["arm"]),
            f"{g['status_counts']['PASS']} / {g['planned_trials']}",
            str(g["status_counts"]["FAIL"]), str(g["status_counts"]["INCONCLUSIVE"]),
            str(g["unavailable_trials"]), timing,
        ]) + " |")
    lines.extend(["", "## Skill versus no-skill", ""])
    for c in summary["arm_comparisons"]:
        name = _md(c["suite_id"] + "/" + c["case_id"])
        if c["comparable"]:
            lines.append(f"- **{name}:** {c['skill_minus_no_skill_pass_percentage_points']:+.2f} percentage points (PASS / all planned trials).")
        else:
            lines.append(f"- **{name}:** not comparable ({', '.join(c['reasons'])}); skill={c['skill_reported']}, no_skill={c['no_skill_reported']} validated reports.")
    lines.extend(["", "Rates use explicit denominators. INCONCLUSIVE is not PASS, and missing/invalid reports are not agent FAILs.",
                  "Timing, token, cost and effort metrics include only values observed in validated RunReports; missing values are not assumed to be zero.",
                  f"Index validation issues: {len(summary['index_issues'])}.", ""])
    return "\n".join(lines)


def _write_exclusive(path: Path, text: str) -> None:
    """Write report next to trusted index; never overwrite previous analysis."""
    if path.is_symlink():
        raise ComparisonError("refusing symlink output")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        stream = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        os.close(fd)
        path.unlink(missing_ok=True)
        raise
    try:
        with stream:
            stream.write(text)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def write_comparison(index_path: str | Path, summary: Mapping[str, Any]) -> tuple[Path, Path]:
    """Write comparison.json and comparison.md beside the existing private index."""
    folder = Path(index_path).parent
    if folder.is_symlink() or folder.parent.is_symlink() or folder.name != summary["benchmark_id"]:
        raise ComparisonError("invalid output folder")
    dest_json, dest_md = folder / "comparison.json", folder / "comparison.md"
    if any(p.exists() or p.is_symlink() for p in (dest_json, dest_md)):
        raise FileExistsError("comparison already exists; choose a new benchmark or remove outputs explicitly")
    _write_exclusive(dest_json, json.dumps(dict(summary), sort_keys=True, indent=2) + "\n")
    _write_exclusive(dest_md, markdown_summary(summary))
    return dest_json, dest_md


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare existing Kerberator benchmark reports; read-only by default")
    parser.add_argument("--index", type=Path, required=True, help="Private benchmark trials.jsonl path")
    parser.add_argument("--write", action="store_true", help="Write comparison.json/md beside the index (exclusive)")
    args = parser.parse_args(argv)
    try:
        result = compare_trials(args.index)
        if args.write:
            json_path, md_path = write_comparison(args.index, result)
            print(json.dumps({"benchmark_id": result["benchmark_id"], "totals": result["totals"],
                              "comparison_json": str(json_path), "comparison_md": str(md_path)}, indent=2))
        else:
            print(json.dumps(result, indent=2))
        return 0 if result["totals"]["index_issues"] == 0 and result["totals"]["unavailable_trials"] == 0 else 1
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f"Benchmark comparison error: {type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
