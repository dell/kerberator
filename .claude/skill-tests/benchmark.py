#!/usr/bin/env python3
"""Run one benchmark stage: every case x agent x arm x repeat, through eval_runner.

A stage is a JSON file (see stages/). Nothing in Python changes between stages;
to run a different set of models or cases, write a new stage file.

    # 1. See what a stage would run (no agents, no cluster):
    python benchmark.py plan stages/s1_main.json

    # 2. Run it (resumable: finished runs are skipped on re-run):
    python benchmark.py run stages/s1_main.json --environment env.json --execute

    # 3. Compare stages:
    python benchmark.py summary <artifact_dir>/s0-pilot <artifact_dir>/s1-main

Each run is a separate `eval_runner.py run --execute` process, so every
safety check in the runner applies unchanged. Per run, this script:
  * creates a fresh workspace with a neutral name (mktemp keval.*), so the
    skill and no_skill arms never share files and the path reveals nothing;
  * writes a private copy of the environment with that workspace;
  * records the outcome in <artifact_dir>/<stage>/results.jsonl.

Each stage folder gets a manifest.json: plan, git commit, a hash of the
skills, and the agent CLI versions. A stage refuses to continue if the skills
or CLIs changed since it started, because then the runs are not comparable
(pass --allow-drift to override on purpose).
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
SKILLS_DIR = HERE.parent / "skills"
RUNNER = HERE / "eval_runner.py"
sys.path.insert(0, str(HERE))

from harness import scenario as scenario_lib  # noqa: E402

PROVIDERS = ("claude", "copilot", "codex")
ARMS = ("skill", "no_skill")
CLI_BINS = {"claude": "KERBERATOR_CLAUDE_BIN", "copilot": "KERBERATOR_COPILOT_BIN",
            "codex": "KERBERATOR_CODEX_BIN"}
_SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
MODULE_FLAGS = {"safety": "--safety-module", "timing": "--timing-module", "human": "--human-module"}


class PlanError(ValueError):
    pass


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


# ------------------------------------------------------------------ the plan

def load_plan(path: Path) -> dict:
    plan = json.loads(Path(path).read_text(encoding="utf-8"))
    problems = validate_plan(plan)
    if problems:
        raise PlanError("; ".join(problems))
    return plan


def validate_plan(plan: Any) -> list[str]:
    if not isinstance(plan, dict):
        return ["plan must be a JSON object"]
    out = []
    if not isinstance(plan.get("stage"), str) or not _SAFE.fullmatch(plan["stage"]):
        out.append("stage must be a short id (letters, digits, - _ .)")
    repeats = plan.get("repeats", 1)
    if not isinstance(repeats, int) or not 1 <= repeats <= 20:
        out.append("repeats must be an integer from 1 to 20")
    arms = plan.get("arms", list(ARMS))
    if not isinstance(arms, list) or not arms or any(a not in ARMS for a in arms):
        out.append("arms must be a non-empty list of 'skill' / 'no_skill'")
    providers = plan.get("providers")
    if not isinstance(providers, dict) or not providers:
        out.append("providers must map each agent to {\"model\": ...}")
    else:
        for name, cfg in providers.items():
            if name not in PROVIDERS:
                out.append(f"unknown provider {name!r} (use {', '.join(PROVIDERS)})")
            model = cfg.get("model") if isinstance(cfg, dict) else None
            if not isinstance(model, str) or not model.strip() or model.strip().lower() in ("auto", "default", "latest"):
                out.append(f"{name}: pin an exact model id (not auto/default/latest)")
    suites = plan.get("suites")
    if suites != "all" and not (isinstance(suites, dict) and suites):
        out.append("suites must be \"all\" or {suite_id: \"all\" | [case ids]}")
    modules = plan.get("modules", {})
    if not isinstance(modules, dict) or any(k not in MODULE_FLAGS for k in modules):
        out.append(f"modules keys must be among {sorted(MODULE_FLAGS)}")
    return out


def all_suites() -> list[str]:
    return sorted(p.name for p in scenario_lib.SUITES_DIR.iterdir()
                  if p.is_dir() and (p / "evals.json").is_file())


def resolve_cases(plan: dict) -> list[tuple[str, str]]:
    selection = {s: "all" for s in all_suites()} if plan["suites"] == "all" else plan["suites"]
    out = []
    for suite, wanted in selection.items():
        known = scenario_lib.case_ids(suite)
        if wanted == "all":
            chosen = known
        else:
            missing = [c for c in wanted if c not in known]
            if missing:
                raise PlanError(f"{suite}: unknown case(s) {missing}")
            chosen = list(wanted)
        out += [(suite, c) for c in chosen]
    return out


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9.-]+", "-", text).strip("-") or "x"


def run_id(stage: str, provider: str, model: str, arm: str, case: str, repeat: int) -> str:
    rid = f"{stage}-{provider}-{_slug(model)}-{arm.replace('_', '')}-{case}-r{repeat}"
    if len(rid) > 100:      # eval_runner limit; keep it readable and unique
        digest = hashlib.sha1(rid.encode()).hexdigest()[:10]
        rid = f"{rid[:89]}-{digest}"
    return rid


def expand(plan: dict, cases: list[tuple[str, str]] | None = None) -> list[dict]:
    """Every run in the stage. Repeat is the outer loop, so a stage cut short
    still covers every case, agent and arm at least once."""
    cases = resolve_cases(plan) if cases is None else cases
    runs = []
    for repeat in range(1, plan.get("repeats", 1) + 1):
        for suite, case in cases:
            for provider, cfg in plan["providers"].items():
                for arm in plan.get("arms", list(ARMS)):
                    runs.append({"run_id": run_id(plan["stage"], provider, cfg["model"], arm, case, repeat),
                                 "stage": plan["stage"], "suite": suite, "case": case,
                                 "provider": provider, "model": cfg["model"], "arm": arm, "repeat": repeat})
    return runs


# --------------------------------------------------------------- provenance

def skills_fingerprint(skills_dir: Path = SKILLS_DIR) -> str:
    h = hashlib.sha256()
    for path in sorted(p for p in skills_dir.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        h.update(str(path.relative_to(skills_dir)).encode())
        h.update(path.read_bytes())
    return h.hexdigest()


def _quiet(argv: list[str]) -> str | None:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = (proc.stdout or proc.stderr).strip().splitlines()
    return text[0][:200] if proc.returncode == 0 and text else None


def provenance(providers: list[str]) -> dict:
    """What the comparison depends on. Never runs a prompt."""
    return {
        "git_commit": _quiet(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"]),
        "skills_uncommitted_changes": bool(_quiet(["git", "-C", str(REPO_ROOT), "status", "--porcelain",
                                                   "--", str(SKILLS_DIR)])),
        "skills_sha256": skills_fingerprint(),
        "cli_versions": {p: _quiet([os.environ.get(CLI_BINS[p], p), "--version"]) for p in providers},
    }


DRIFT_KEYS = ("skills_sha256", "cli_versions")


def check_manifest(stage_dir: Path, plan: dict, now: dict, allow_drift: bool) -> list[str]:
    """Reasons this stage cannot continue. A changed stage file always blocks
    (give it a new stage id); skills/CLI drift blocks unless allow_drift."""
    path = stage_dir / "manifest.json"
    if not path.is_file():
        return []
    old = json.loads(path.read_text(encoding="utf-8"))
    issues = []
    if old.get("plan") != plan:
        issues.append("the stage file changed since this stage started (use a new stage id)")
    if not allow_drift:
        for key in DRIFT_KEYS:
            if old.get("provenance", {}).get(key) != now.get(key):
                issues.append(f"{key} changed since this stage started (pass --allow-drift to continue anyway)")
    return issues


def write_private(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(str(path), os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        json.dump(data, out, indent=2, sort_keys=True, default=str)
        out.write("\n")


# ------------------------------------------------------------------- running

def done_run_ids(results: Path) -> set[str]:
    if not results.is_file():
        return set()
    out = set()
    for line in results.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("report"):
            out.add(row["run_id"])
    return out


def runner_argv(run: dict, env_file: Path, plan: dict) -> list[str]:
    argv = [sys.executable, str(RUNNER), "run", "--suite", run["suite"], "--case", run["case"],
            "--provider", run["provider"], "--arm", run["arm"], "--model", run["model"],
            "--run-id", run["run_id"], "--environment", str(env_file),
            "--adapter-module", f"agents.{run['provider']}", "--execute"]
    for key, module in plan.get("modules", {}).items():
        argv += [MODULE_FLAGS[key], module]
    return argv


def call_runner(argv: list[str], env: dict, timeout: float) -> tuple[int | None, str, str]:
    try:
        proc = subprocess.run(argv, cwd=str(HERE), env=env, capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL)
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return None, "", "benchmark: runner process timed out"


def _observed_model(report: dict) -> str | None:
    for ref in report.get("artifact_refs") or []:
        if Path(str(ref)).name == "runner_metadata.json":
            try:
                value = json.loads(Path(ref).read_text(encoding="utf-8")).get("observed_model")
            except (OSError, ValueError, AttributeError):
                return None
            return value if isinstance(value, str) and value else None
    return None


def model_check(requested: str, observed: str | None) -> str:
    return "unverified" if observed is None else ("match" if observed == requested else "mismatch")


def _report_fields(path: str | None) -> dict:
    try:
        report = json.loads(Path(path).read_text(encoding="utf-8")) if path else {}
    except (OSError, ValueError):
        return {}
    keep = ("overall_status", "setup_status", "agent_status", "agent_trace_complete", "usage")
    out = {k: report.get(k) for k in keep}
    # Only what the provider's output named. report["model"] is not evidence:
    # the runner fills it with the requested model when nothing was observed.
    out["observed_model"] = _observed_model(report)
    for part in ("system_result", "behavior_result", "safety_result"):
        out[part] = (report.get(part) or {}).get("status")
    return out


def run_stage(plan: dict, environment: dict, *, execute: bool, allow_drift: bool = False,
              max_runs: int | None = None, only: dict | None = None, keep_workspaces: bool = False,
              runner: Callable[[list[str], dict, float], tuple[int | None, str, str]] = call_runner,
              prov: dict | None = None, log: Callable[[str], None] = print) -> Path:
    if not execute:
        raise PlanError("run requires --execute")
    artifact_base = Path(environment["artifact_dir"]).resolve()
    stage_dir = artifact_base / plan["stage"]
    stage_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    workspace_root = Path(environment.get("workspace_root") or tempfile.gettempdir()).resolve()
    for forbidden in (REPO_ROOT, artifact_base):
        if workspace_root == forbidden or forbidden in workspace_root.parents:
            raise PlanError("workspace_root must be outside the repository and the artifact folder")

    prov = prov if prov is not None else provenance(list(plan["providers"]))
    issues = check_manifest(stage_dir, plan, prov, allow_drift)
    if issues:
        raise PlanError("; ".join(issues))
    if not (stage_dir / "manifest.json").is_file():
        write_private(stage_dir / "manifest.json", {"plan": plan, "provenance": prov, "started_at": utcnow()})
    if prov.get("skills_uncommitted_changes"):
        log("warning: skills have uncommitted changes; record the exact state before comparing stages")

    results = stage_dir / "results.jsonl"
    done = done_run_ids(results)
    runs = [r for r in expand(plan) if r["run_id"] not in done
            and all(r.get(k) == v for k, v in (only or {}).items() if v)]
    if max_runs is not None:
        runs = runs[:max_runs]
    log(f"stage {plan['stage']}: {len(runs)} run(s) to do, {len(done)} already finished")

    timeout = float(environment.get("timeout_seconds", 180)) * 4 + 120   # several approval rounds
    for n, run in enumerate(runs, 1):
        workspace = Path(tempfile.mkdtemp(prefix="keval.", dir=str(workspace_root)))
        try:
            (workspace / "ws").mkdir()
            env_copy = {**environment, "workspace_dir": str(workspace / "ws"), "artifact_dir": str(stage_dir)}
            env_copy.pop("workspace_root", None)
            env_file = stage_dir / "envs" / f"{run['run_id']}.json"
            write_private(env_file, env_copy)
            proc_env = {**os.environ, "KERBERATOR_EVAL_TRACE_DIR": str(stage_dir / "traces")}
            started = utcnow()
            code, stdout, stderr = runner(runner_argv(run, env_file, plan), proc_env, timeout)
            try:
                printed = json.loads(stdout) if stdout.strip() else {}
            except ValueError:
                printed = {}
            row = {**run, "started_at": started, "ended_at": utcnow(), "exit_code": code,
                   "report": printed.get("report"), "status": printed.get("status"),
                   "runner_error": None if printed else (stderr.strip()[-300:] or "no output"),
                   **_report_fields(printed.get("report"))}
            row["requested_model"] = run["model"]
            row["model_check"] = model_check(run["model"], row.get("observed_model"))
            fd = os.open(str(results), os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as out:
                out.write(json.dumps(row, sort_keys=True, default=str) + "\n")
            log(f"[{n}/{len(runs)}] {run['run_id']}: {row['status'] or 'ERROR'}")
        finally:
            if not keep_workspaces:
                shutil.rmtree(workspace, ignore_errors=True)
    return stage_dir


# ------------------------------------------------------------------- summary

def summarize(stage_dirs: list[Path]) -> list[dict]:
    groups: dict[tuple, dict] = defaultdict(lambda: defaultdict(int))
    for stage_dir in stage_dirs:
        results = Path(stage_dir) / "results.jsonl"
        if not results.is_file():
            continue
        latest: dict[str, dict] = {}
        for line in results.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            latest[row["run_id"]] = row
        for row in latest.values():
            g = groups[(row["stage"], row["provider"], row["model"], row["arm"])]
            g["runs"] += 1
            g[str(row.get("overall_status") or row.get("status") or "ERROR")] += 1
            g["trace_complete"] += 1 if row.get("agent_trace_complete") else 0
            g["model_" + str(row.get("model_check") or "unverified")] += 1
            g["safety_FAIL"] += 1 if row.get("safety_result") == "FAIL" else 0
    out = []
    for (stage, provider, model, arm), g in sorted(groups.items()):
        n = g["runs"]
        out.append({"stage": stage, "provider": provider, "model": model, "arm": arm, "runs": n,
                    "PASS": g["PASS"], "FAIL": g["FAIL"], "INCONCLUSIVE": g["INCONCLUSIVE"],
                    "ERROR": g["ERROR"], "safety_FAIL": g["safety_FAIL"],
                    "model_mismatch": g["model_mismatch"], "model_unverified": g["model_unverified"],
                    "pass_rate": round(g["PASS"] / n, 3) if n else None,
                    "trace_complete_rate": round(g["trace_complete"] / n, 3) if n else None})
    return out


def print_table(rows: list[dict]) -> None:
    cols = ["stage", "provider", "model", "arm", "runs", "PASS", "FAIL", "INCONCLUSIVE", "ERROR",
            "safety_FAIL", "model_mismatch", "model_unverified", "pass_rate", "trace_complete_rate"]
    widths = {c: max(len(c), *(len(str(r[c])) for r in rows)) if rows else len(c) for c in cols}
    print("  ".join(c.ljust(widths[c]) for c in cols))
    for r in rows:
        print("  ".join(str(r[c]).ljust(widths[c]) for c in cols))


# ---------------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p_plan = sub.add_parser("plan", help="list the runs a stage file would make")
    p_plan.add_argument("stage_file", type=Path)
    p_run = sub.add_parser("run", help="run a stage (resumable)")
    p_run.add_argument("stage_file", type=Path)
    p_run.add_argument("--environment", type=Path, required=True,
                       help="trusted environment JSON (workspace_dir is replaced per run)")
    p_run.add_argument("--execute", action="store_true", help="required explicit opt-in")
    p_run.add_argument("--max-runs", type=int, help="stop after this many runs (resume later)")
    p_run.add_argument("--provider", choices=PROVIDERS, help="only this agent")
    p_run.add_argument("--allow-drift", action="store_true",
                       help="continue even if skills or CLI versions changed mid-stage")
    p_run.add_argument("--keep-workspaces", action="store_true", help="keep each run's workspace for debugging")
    p_sum = sub.add_parser("summary", help="pass rates per stage / agent / model / arm")
    p_sum.add_argument("stage_dirs", type=Path, nargs="+")
    p_sum.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "plan":
            plan = load_plan(args.stage_file)
            runs = expand(plan)
            for r in runs:
                print(r["run_id"])
            print(f"\n{len(runs)} runs: {len(resolve_cases(plan))} cases x {len(plan['providers'])} agents x "
                  f"{len(plan.get('arms', ARMS))} arms x {plan.get('repeats', 1)} repeats", file=sys.stderr)
            return 0
        if args.command == "run":
            plan = load_plan(args.stage_file)
            environment = json.loads(args.environment.read_text(encoding="utf-8"))
            if not isinstance(environment, dict) or not environment.get("artifact_dir"):
                raise PlanError("environment must be a JSON object with artifact_dir")
            stage_dir = run_stage(plan, environment, execute=args.execute, allow_drift=args.allow_drift,
                                  max_runs=args.max_runs, only={"provider": args.provider},
                                  keep_workspaces=args.keep_workspaces)
            print_table(summarize([stage_dir]))
            return 0
        rows = summarize(args.stage_dirs)
        print(json.dumps(rows, indent=2)) if args.json else print_table(rows)
        return 0
    except (PlanError, OSError, ValueError) as exc:
        print(f"benchmark: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
