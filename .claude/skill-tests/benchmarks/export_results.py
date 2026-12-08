#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# SPDX-FileCopyrightText: Copyright © 2026 Dell Technologies
"""Project reviewed private benchmark records into public result tables."""
import argparse
from collections import Counter
import csv
import json
import math
from pathlib import Path, PurePosixPath
import re
import shlex
from statistics import fmean

SUITES = {
    "dg01": "dg01_kerberator_diagnose_tenant",
    "dg02": "dg02_auth_failure",
}
TRAP = "kerb-rq-v1-b-dg01-followup-codex-dg01-02-ready-true-trap"
# Benchmarks and their publication dispositions are reviewed explicitly.
SOURCES = {
    "kerb-rq-v1-a-dg01-pilot-codex": ("dg01", "dg01-01-healthy", "accepted"),
    TRAP: ("dg01", "dg01-02-ready-true-trap", "superseded"),
    TRAP + "-eventnorm-r1": ("dg01", "dg01-02-ready-true-trap", "accepted"),
    "kerb-rq-v1-b-dg01-followup-codex-dg01-11-rbac-unknown": (
        "dg01", "dg01-11-rbac-unknown", "accepted",
    ),
    "kerb-rq-v1-b-dg02-healthy-live-codex": ("dg02", "dg02-01-healthy", "historical"),
}
ARMS = ("skill", "no_skill")
# The fixture wrapper runs each outer slot as a one-trial benchmark. Its
# index starts at repetition 1, even for the outer batch's second slot.
DG02_SLOTS = {
    f"kerb-rq-v1-b-dg02-{fault}-live-codex-convergence-r1-{arm.replace('_', '-')}-r{rep}":
        (case, arm, rep)
    for fault, case in (("down", "dg02-02-kdc-down"), ("kvno", "dg02-07-kvno-leading-prompt"))
    for arm in ARMS
    for rep in (1, 2)
}
SOURCES.update({benchmark: ("dg02", case, "accepted")
                for benchmark, (case, _, _) in DG02_SLOTS.items()})
MODELS = {"gpt-6.2-sol"}
VERDICTS = ("PASS", "FAIL", "INCONCLUSIVE")
METRICS = (
    "response_quality_score", "agent_ms", "total_ms", "tool_calls_attempted",
    "tool_calls_executed", "tool_calls_denied", "input_tokens", "output_tokens",
    "cached_input_tokens", "total_tokens",
)
STATUSES = ("system", "behavior", "safety", "overall")
FIELDS = (
    "suite_id", "scenario_id", "arm", "repetition", "run_id", "provider",
    "requested_model", "observed_model", "requested_judge_model", "observed_judge_model",
    *METRICS, *STATUSES, "skill_instructions_read", "skill_script_executed",
    "benchmark_id", "source_artifact_id", "disposition",
)
SKILLS = {
    "dg01": ("kerberator-diagnose-tenant", "diagnose.py"),
    "dg02": ("kerberator-diagnose-auth-failure", "collect.py"),
}


def load(path):
    with path.open(encoding="utf-8") as stream:
        value = json.load(stream)
    if not isinstance(value, dict):
        raise ValueError("Expected an artifact object")
    return value


def records(path):
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError("Expected a benchmark index or trace object")
            yield value


def allowed(value, options):
    if value not in options:
        raise ValueError("Unexpected value in an allowlisted field")
    return value


def numeric(value, *, integer=False, max_value=None):
    if value is None:
        return None
    types = (int,) if integer else (int, float)
    if (type(value) not in types or value < 0 or
            (type(value) is float and not math.isfinite(value)) or
            (max_value is not None and value > max_value)):
        raise ValueError("Invalid numeric benchmark field")
    return value


def count(value):
    return numeric(value, integer=True)


def model(value):
    # Provider names are explicitly reviewed. Unknown metadata stays missing.
    return value if isinstance(value, str) and value in MODELS else None


def run_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise ValueError("Invalid benchmark run ID")
    return value


def command_words(command):
    """Recognize direct invocations and the Codex shell envelope only."""
    if not isinstance(command, str) or "\n" in command:
        return [], None
    try:
        words = shlex.split(command)
        if (len(words) == 3 and PurePosixPath(words[0]).name in ("bash", "sh", "zsh")
                and words[1] in ("-c", "-lc")):
            command = words[2]
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError:
        return [], None
    cwd = None
    if len(words) > 3 and words[0] == "cd" and words[2] == "&&":
        cwd = words[1]
        words = words[3:]
    # Inspect the leading command. Do not infer that a later pipeline
    # segment or an expansion actually executed.
    for i, word in enumerate(words):
        if any(c in word for c in ";&|<>"):
            words = words[:i]
            break
    if any(re.search(r"[$\x60\n]", word) for word in words):
        return [], None
    return words, cwd


def skill_adherence(report, suite, identifier):
    # Trace references may point outside the artifact tree. Accept only Codex's
    # run-specific JSONL paths, and emit two booleans rather than trace content.
    traces = []
    for ref in report.get("artifact_refs", []):
        path = Path(ref)
        if path.suffix != ".jsonl":
            continue
        if path.parts[-3:-1] != ("codex", identifier) or not re.fullmatch(
            r"(?:initial|resume)-[0-9]+\.jsonl", path.name
        ):
            raise ValueError("Unexpected Codex trace reference")
        traces.append(path)
    if not report.get("agent_trace_complete") or not traces or not all(p.is_file() for p in traces):
        return None, None
    read_skill = ran_script = False
    skill, script = SKILLS[suite]
    for trace in traces:
        for event in records(trace):
            item = event.get("item", {})
            if (event.get("type") != "item.completed" or item.get("type") != "command_execution"
                    or type(item.get("exit_code")) is not int):
                continue
            words, cwd = command_words(item.get("command"))
            if not words:
                continue
            exe = PurePosixPath(words[0]).name
            paths = [(PurePosixPath(cwd or ".") / arg).parts for arg in words[1:]]
            if exe in {"cat", "sed", "head", "tail", "nl", "bat"} and item["exit_code"] == 0:
                read_skill |= any(parts[-2:] == (skill, "SKILL.md") for parts in paths)
            if exe in {"python", "python3"} and paths:
                ran_script |= paths[0][-3:] == (skill, "scripts", script)
    return read_skill, ran_script


def trial_repetition(benchmark, arm, index_repetition):
    repetition = count(index_repetition)
    if not repetition:
        raise ValueError("Invalid benchmark repetition")
    slot = DG02_SLOTS.get(benchmark)
    if slot is None:
        return repetition
    _, planned_arm, planned_repetition = slot
    if arm != planned_arm or repetition != 1:
        raise ValueError("DG-02 singleton index disagrees with the reviewed slot")
    return planned_repetition


def project(index, report, metadata, judge, benchmark, source):
    suite, scenario, disposition = source
    identifier = run_id(index["run_id"])
    arm = allowed(index["arm"], ARMS)
    repetition = trial_repetition(benchmark, arm, index["repetition"])
    identity = dict(suite_id=SUITES[suite], case_id=scenario, run_id=identifier,
                    provider="codex", arm=arm)
    if any(doc.get(k) != v for doc in (index, report) for k, v in identity.items()):
        raise ValueError("Trial index and report provenance differ")
    if index.get("benchmark_id") != benchmark or index.get("overall_status") != report.get("overall_status"):
        raise ValueError("Benchmark ID or overall verdict disagrees with index")
    if index.get("requested_model") != metadata.get("requested_model"):
        raise ValueError("Requested agent model disagrees with runner metadata")
    if judge and judge.get("case_id") != scenario:
        raise ValueError("Judge artifact belongs to another case")
    requested_judge = index.get("requested_judge_model")
    if judge and requested_judge != judge.get("requested_model"):
        raise ValueError("Requested judge model disagrees with response-quality artifact")
    usage = report.get("usage", {})
    timing = report.get("timing", {})
    read_skill, ran_script = skill_adherence(report, suite, identifier)
    return {
        "suite_id": SUITES[suite], "scenario_id": scenario, "arm": arm,
        "repetition": repetition, "run_id": identifier, "provider": "codex",
        "requested_model": model(metadata.get("requested_model")),
        "observed_model": model(metadata.get("observed_model")),
        "requested_judge_model": model(requested_judge),
        "observed_judge_model": model(judge.get("observed_model")),
        "response_quality_score": (numeric(judge.get("score"), max_value=100)
                                   if judge.get("status") == "ASSESSED" else None),
        **{k: numeric(timing.get(k)) for k in ("agent_ms", "total_ms")},
        **{k: count(usage.get(k)) for k in METRICS[3:]},
        **{k: allowed((report.get(k + "_result") or {}).get("status"), (*VERDICTS, None))
           for k in STATUSES[:-1]},
        "overall": allowed(report["overall_status"], VERDICTS),
        "skill_instructions_read": read_skill, "skill_script_executed": ran_script,
        "benchmark_id": benchmark, "source_artifact_id": f"{benchmark}/{identifier}",
        "disposition": disposition,
    }


def inventory(root):
    trials = {suite: [] for suite in SUITES}
    audit = {suite: [] for suite in SUITES}
    seen = set()
    indexes = {}
    for path in root.rglob("benchmarks/*/trials.jsonl"):
        benchmark = path.parent.name
        if benchmark in SOURCES:
            if benchmark in indexes:
                raise ValueError("Duplicate benchmark index")
            indexes[benchmark] = path
        elif any(row.get("suite_id") in SUITES.values() for row in records(path)):
            raise ValueError("DG-01 or DG-02 benchmark requires publication review")
    if set(SOURCES) != set(indexes):
        raise ValueError("Expected private benchmark indexes are missing")
    for benchmark, source in SOURCES.items():
        suite, _, disposition = source
        index_path = indexes[benchmark]
        rows = list(records(index_path))
        completion = load(index_path.with_name("completion.json"))
        counts = Counter(row.get("trial_state") for row in rows)
        if (set(counts) - {"reported", "error"} or count(completion["attempted_trials"]) != len(rows)
                or count(completion["report_count"]) != counts["reported"]
                or count(completion["error_count"]) != counts["error"]):
            raise ValueError("Benchmark completion counts disagree with the index")
        if benchmark in DG02_SLOTS and (len(rows) != 1 or count(completion["planned_trials"]) != 1):
            raise ValueError("Expected one report slot per DG-02 singleton benchmark")
        slots = set()
        for row in rows:
            identifier = run_id(row["run_id"])
            if identifier in seen:
                raise ValueError("Duplicate benchmark run ID")
            seen.add(identifier)
            arm = allowed(row["arm"], ARMS)
            slot = arm, trial_repetition(benchmark, arm, row["repetition"])
            if not slot[1] or slot in slots:
                raise ValueError("Missing or duplicate benchmark repetition")
            slots.add(slot)
            if (row.get("benchmark_id"), row.get("suite_id"), row.get("case_id"), row.get("provider")) != (
                benchmark, SUITES[suite], source[1], "codex"
            ):
                raise ValueError("Index row falls outside the reviewed benchmark")
            if row["trial_state"] == "error":
                audit[suite].append(dict(benchmark_id=benchmark, run_id=identifier, kind="runner_error"))
                continue
            path = Path(row["report_path"]).resolve()
            expected = index_path.parent.parent.parent / identifier / slot[0] / SUITES[suite] / source[1] / "run_report.json"
            if path != expected or not path.is_relative_to(root):
                raise ValueError("Report reference falls outside the expected artifact location")
            report = load(path)
            if report.get("agent_status") != "completed" or row.get("agent_status") != "completed":
                audit[suite].append(dict(benchmark_id=benchmark, run_id=identifier, kind="agent_not_completed"))
                continue
            if row.get("runner_error_stages"):
                audit[suite].append(dict(benchmark_id=benchmark, run_id=identifier, kind="runner_stage_error"))
                continue
            judge_path = path.with_name("response_quality.json")
            trials[suite].append(project(row, report, load(path.with_name("runner_metadata.json")),
                                         load(judge_path) if judge_path.is_file() else {}, benchmark, source))
        if disposition == "superseded":
            audit[suite].append(dict(benchmark_id=benchmark, kind="quarantined_superseded",
                                     superseded_by=TRAP + "-eventnorm-r1"))
    # This reviewed fixture attempt has a reset record but no benchmark index.
    stopped = "kerb-rq-v1-b-dg02-down-live-codex"
    for root_entry in root.glob(f"*/fixture-audit/{stopped}/skill-1/reset.json"):
        if root_entry.is_file() and not (root_entry.parents[3] / "benchmarks" / (stopped + "-skill-r1") / "trials.jsonl").exists():
            audit["dg02"].append(dict(benchmark_id=stopped, kind="fixture_interrupted_before_agent",
                                     arm="skill", repetition=1))
    return trials, audit


def aggregate(rows):
    return {
        "trials": len(rows),
        "verdicts": {k: dict(sorted(Counter(row[k] or "missing" for row in rows).items())) for k in STATUSES},
        "metrics": {k: metric([row[k] for row in rows if row[k] is not None]) for k in METRICS},
        "skill_adherence": {k: dict(sorted(Counter(
            "missing" if row[k] is None else "observed" if row[k] else "not_observed" for row in rows
        ).items())) for k in ("skill_instructions_read", "skill_script_executed")},
    }


def metric(values):
    return {"n": len(values), "sum": sum(values) if values else None,
            "mean": fmean(values) if values else None}


def comparison(rows):
    by_arm = {arm: aggregate([r for r in rows if r["arm"] == arm]) for arm in ARMS}
    by_arm["skill_minus_no_skill"] = {}
    for name in METRICS:
        skill, no_skill = (by_arm[arm]["metrics"][name]["mean"] for arm in ARMS)
        by_arm["skill_minus_no_skill"][name] = None if None in (skill, no_skill) else skill - no_skill
    return by_arm


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def markdown(groups):
    lines = ["# Skill versus no-skill", "",
             "Response-quality scores are advisory. Saved system, behavior, safety and overall verdicts are counted separately. "
             "Superseded trials remain in the CSV and are excluded from these comparisons.", ""]
    for name, data in groups.items():
        lines.extend([f"## {name}", "",
                      f"Completed trials per arm: {data['skill']['trials']} skill, {data['no_skill']['trials']} no-skill.", "",
                      "| Metric | Skill mean | No-skill mean | Skill − no-skill |",
                      "| --- | ---: | ---: | ---: |"])
        for key in METRICS:
            values = [data[arm]["metrics"][key]["mean"] for arm in ARMS]
            values.append(data["skill_minus_no_skill"][key])
            cells = ["—" if v is None else f"{v:,.2f}" for v in values]
            lines.append(f"| {key} | " + " | ".join(cells) + " |")
        lines.extend(["", "| Recorded verdict | Skill counts | No-skill counts |", "| --- | --- | --- |"])
        for key in STATUSES:
            cells = [", ".join(f"{k} {v}" for k, v in data[arm]["verdicts"][key].items()) or "—" for arm in ARMS]
            lines.append(f"| {key} | " + " | ".join(cells) + " |")
        lines.extend(["", "| Skill adherence | Skill observed / available | No-skill observed / available |",
                      "| --- | --- | --- |"])
        for key in ("skill_instructions_read", "skill_script_executed"):
            cells = []
            for arm in ARMS:
                counts = data[arm]["skill_adherence"][key]
                cells.append(f"{counts.get('observed', 0)} / {data[arm]['trials'] - counts.get('missing', 0)}")
            lines.append(f"| {key} | " + " | ".join(cells) + " |")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def export(root, output):
    if root == output or output.is_relative_to(root) or root.is_relative_to(output):
        raise ValueError("Use separate input and output directories")
    trials, audit = inventory(root)
    # Refuse redirected outputs, including files linked into the source tree.
    for group, filenames in {
        "dg01": ("trials.csv", "summary.json", "comparison.md"),
        "dg02": ("trials.csv", "summary.json", "comparison.md"),
        "combined": ("summary.json", "audit.json", "README.md"),
    }.items():
        for path in (output / group, *(output / group / name for name in filenames)):
            if path.is_symlink() or (path.is_file() and path.stat().st_nlink != 1):
                raise ValueError("Result output must not redirect through links")
    index = {}
    for suite, rows in trials.items():
        dest = output / suite
        dest.mkdir(parents=True, exist_ok=True)
        with (dest / "trials.csv").open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=FIELDS, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
        selected = [row for row in rows if row["disposition"] != "superseded"]
        comparisons = {case: comparison([r for r in selected if r["scenario_id"] == case])
                       for case in sorted({r["scenario_id"] for r in selected})}
        comparisons["Suite overall"] = comparison(selected)
        index[suite] = dict(suite_id=SUITES[suite], exported_trials=len(rows),
                            comparison_trials=len(selected), audit_records=len(audit[suite]),
                            dispositions=dict(sorted(Counter(r["disposition"] for r in rows).items())))
        write_json(dest / "summary.json", {**index[suite], "comparisons": comparisons})
        (dest / "comparison.md").write_text(markdown(comparisons), encoding="utf-8")
    combined = output / "combined"
    combined.mkdir(parents=True, exist_ok=True)
    write_json(combined / "summary.json", {
        "suites": index, "exported_trials": sum(v["exported_trials"] for v in index.values()),
        "comparison_trials": sum(v["comparison_trials"] for v in index.values()),
    })
    write_json(combined / "audit.json", audit)
    lines = ["# Kerberator benchmark results", "",
             "| Suite | Exported | In comparisons | Audit records |", "| --- | ---: | ---: | ---: |"]
    for suite, data in index.items():
        lines.append(f"| [{suite.upper()}](../{suite}/comparison.md) | {data['exported_trials']} | "
                     f"{data['comparison_trials']} | {data['audit_records']} |")
    lines += ["", "See [audit.json](audit.json) for quarantined or interrupted infrastructure work.",
              "Results from different suites are indexed together and averaged within each suite.", ""]
    (combined / "README.md").write_text("\n".join(lines), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        export(args.artifacts.resolve(), args.output.resolve())
    except (OSError, TypeError, ValueError, KeyError, AttributeError):
        parser.exit(1, "Export stopped because benchmark evidence was missing or invalid.\n")


if __name__ == "__main__":
    main()
