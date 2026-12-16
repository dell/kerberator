#!/usr/bin/env python3
"""Repeated Kerberator evaluations using the existing single-case runner.

This module deliberately does NOT implement agent execution, suite setup,
verification, approval, safety grading, or Kubernetes access. Each trial calls
``eval_runner.evaluate_one`` and stores a private JSONL index of its reports.

Default mode is ``plan`` (no execution or files created). To execute fixture
or live trials, BOTH a configured execution_mode and an explicit execute=True
opt-in plus trusted environment.allow_agent_execution=True are required.

Offline unit tests should use a mock agent and mock suite plugged into the
*real* evaluate_one, following tests/test_eval_runner.py.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field, replace
import importlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from types import MappingProxyType
from typing import Any, Mapping, Sequence
from uuid import uuid4

from eval_runner import EvaluationConfig, evaluate_one
from grading.response_quality import JUDGE_ENTRY_POINTS
from grading.results import RunReport
from harness import environment as envlib

# skill-tests/benchmark_runner.py -> skill-tests -> repo root
_REPO_ROOT = Path(__file__).resolve().parents[1]
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
_SAFE_MODULE = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$")
_ARMS = {"skill", "no_skill"}
_MODES = {"plan", "fixture", "live"}


def _safe_id(value: Any, label: str) -> str:
    if not isinstance(value, str) or value in (".", "..") or not _SAFE_ID.fullmatch(value):
        raise ValueError(f"{label} must be a safe nonempty identifier")
    return value


@dataclass(frozen=True)
class BenchmarkConfig:
    """Experiment specification. suite_cases maps suite IDs to case-ID lists."""

    suite_cases: Mapping[str, Sequence[str]]
    provider: str = "mock"
    model: str | None = None
    arms: tuple[str, ...] = ("skill", "no_skill")
    trials_per_arm: int = 3
    execution_mode: str = "plan"      # plan | fixture | live
    benchmark_id: str = field(default_factory=lambda: uuid4().hex)
    max_trials: int = 60              # explicit limit against accidental mass runs
    judge_module: str | None = None
    judge_model: str | None = None
    judge_mode: str = "legacy"

    def __post_init__(self) -> None:
        _safe_id(self.benchmark_id, "benchmark_id")
        _safe_id(self.provider, "provider")
        if self.model is not None and (not isinstance(self.model, str) or not self.model.strip()):
            raise ValueError("model must be a nonempty string or None")
        if self.judge_module is not None and (
            not isinstance(self.judge_module, str) or
            not _SAFE_MODULE.fullmatch(self.judge_module)
        ):
            raise ValueError("judge_module must be a dotted Python module name")
        if self.judge_model is not None and (
            not isinstance(self.judge_model, str) or not self.judge_model.strip()
        ):
            raise ValueError("judge_model must be a nonempty string or None")
        if self.judge_mode not in JUDGE_ENTRY_POINTS:
            raise ValueError("judge_mode must be legacy or response_quality")
        if self.judge_model and not self.judge_module:
            raise ValueError("judge_model requires judge_module")
        if self.execution_mode not in _MODES:
            raise ValueError("execution_mode must be plan, fixture, or live")
        if type(self.trials_per_arm) is not int or self.trials_per_arm < 1:
            raise ValueError("trials_per_arm must be a positive integer")
        if type(self.max_trials) is not int or self.max_trials < 1:
            raise ValueError("max_trials must be a positive integer")
        if not isinstance(self.suite_cases, Mapping) or not self.suite_cases:
            raise ValueError("suite_cases must be a nonempty mapping")
        if not isinstance(self.arms, (tuple, list)) or not self.arms:
            raise ValueError("arms must contain skill and/or no_skill")
        arms = tuple(self.arms)
        if (any(not isinstance(x, str) or x not in _ARMS for x in arms) or
                len(set(arms)) != len(arms)):
            raise ValueError("arms must be unique and limited to skill/no_skill")
        object.__setattr__(self, "arms", arms)
        suite_cases: dict[str, tuple[str, ...]] = {}
        for suite, cases in self.suite_cases.items():
            _safe_id(suite, "suite_id")
            if isinstance(cases, (str, bytes)) or not isinstance(cases, (list, tuple)) or not cases:
                raise ValueError(f"suite {suite}: cases must be a nonempty list")
            if any(not isinstance(case, str) for case in cases):
                raise ValueError(f"suite {suite}: case IDs must be strings")
            for case in cases:
                _safe_id(case, "case_id")
            if len(set(cases)) != len(cases):
                raise ValueError(f"suite {suite}: duplicate case IDs")
            suite_cases[suite] = tuple(cases)
        object.__setattr__(self, "suite_cases", MappingProxyType(suite_cases))
        if self.trial_count > self.max_trials:
            raise ValueError(
                f"experiment requests {self.trial_count} trials, exceeding max_trials={self.max_trials}"
            )

    @property
    def trial_count(self) -> int:
        return sum(len(cases) for cases in self.suite_cases.values()) * len(self.arms) * self.trials_per_arm

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "BenchmarkConfig":
        if not isinstance(value, Mapping):
            raise ValueError("benchmark configuration must be a JSON object")
        data = dict(value)
        if "arms" in data:
            data["arms"] = tuple(data["arms"]) if isinstance(data["arms"], list) else data["arms"]
        return cls(**data)

    def public_metadata(self) -> dict[str, Any]:
        """Configuration identifiers only: never store environment/credentials/prompts."""
        return {
            "schema_version": "1.0",
            "benchmark_id": self.benchmark_id,
            "suite_cases": {k: list(v) for k, v in sorted(self.suite_cases.items())},
            "provider": self.provider,
            "model": self.model,
            "judge_module": self.judge_module,
            "judge_model": self.judge_model,
            **({"judge_mode": self.judge_mode} if self.judge_mode != "legacy" else {}),
            "arms": list(self.arms),
            "trials_per_arm": self.trials_per_arm,
            "execution_mode": self.execution_mode,
            "max_trials": self.max_trials,
            "planned_trials": self.trial_count,
        }


@dataclass
class BenchmarkResult:
    benchmark_id: str
    planned_trials: int
    attempted_trials: int = 0
    report_count: int = 0
    error_count: int = 0
    index_path: Path | None = None
    config_path: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "benchmark_id": self.benchmark_id,
            "planned_trials": self.planned_trials,
            "attempted_trials": self.attempted_trials,
            "report_count": self.report_count,
            "error_count": self.error_count,
            "index_path": str(self.index_path) if self.index_path else None,
            "config_path": str(self.config_path) if self.config_path else None,
        }


def _trial_specs(config: BenchmarkConfig):
    """Stable trial ordering; unique IDs prevent accidental report collisions."""
    for suite_id in sorted(config.suite_cases):
        for case_id in sorted(config.suite_cases[suite_id]):
            for arm in config.arms:
                for repeat in range(1, config.trials_per_arm + 1):
                    yield suite_id, case_id, arm, repeat, uuid4().hex


def _write_json_exclusive(path: Path, document: Mapping[str, Any]) -> None:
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
            json.dump(document, stream, indent=2, sort_keys=True)
            stream.write("\n")
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _write_json_atomic(path: Path, document: Mapping[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        _write_json_exclusive(temporary, document)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _create_private_output_dir(env: Mapping[str, Any], benchmark_id: str) -> Path:
    """Keep benchmark index under trusted private artifact root, never workspace."""
    issues = envlib.problems(dict(env))
    if issues:
        raise ValueError("invalid evaluator artifact/workspace boundary")
    root = Path(env["artifact_dir"]).resolve()
    workspace = Path(env["workspace_dir"]).resolve()
    if root == workspace or workspace in root.parents:
        raise ValueError("benchmark artifacts must be outside the agent workspace")
    base = root / "benchmarks"
    destination = base / benchmark_id
    if base.is_symlink() or base.resolve() != base or not base.resolve().is_relative_to(root):
        raise ValueError("benchmarks directory resolves outside artifact root")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("benchmark_id already has an output directory; choose another ID")
    # Create only after all validation and opt-in checks have passed.
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    if base.is_symlink() or not base.is_dir() or base.resolve() != base:
        raise ValueError("benchmarks directory must be a real directory")
    base.chmod(0o700)
    destination.mkdir(mode=0o700, exist_ok=False)
    destination.chmod(0o700)
    return destination


def _verify_report(report: RunReport, path: Path, artifact_root: Path,
                   *, run_id: str, suite: str, case: str, arm: str, provider: str) -> RunReport:
    """Reject invalid/mismatched reports rather than indexing them as observations."""
    if not isinstance(report, RunReport):
        raise TypeError("evaluate_one did not return a RunReport")
    source = Path(path)
    if source.is_symlink() or not source.is_file():
        raise ValueError("evaluation report file is missing or a symlink")
    resolved = source.resolve()
    if not resolved.is_relative_to(artifact_root):
        raise ValueError("evaluation report is outside trusted artifact root")
    saved = RunReport.from_dict(json.loads(resolved.read_text(encoding="utf-8")))
    for result in (report, saved):
        if ((result.run_id, result.suite_id, result.case_id, result.arm, result.provider) !=
                (run_id, suite, case, arm, provider)):
            raise ValueError("evaluation report identity does not match scheduled trial")
    if saved.to_dict() != report.to_dict():
        raise ValueError("returned evaluation report differs from saved report")
    return saved


def _runner_error_stages(report: RunReport, artifact_root: Path) -> list[str]:
    """Read runner-owned error STAGES only; never copy exception text or traces."""
    for ref in report.artifact_refs:
        path = Path(ref)
        if path.name != "runner_metadata.json" or path.is_symlink():
            continue
        resolved = path.resolve()
        if not resolved.is_relative_to(artifact_root) or not resolved.is_file():
            continue
        try:
            metadata = json.loads(resolved.read_text(encoding="utf-8"))
            stage_errors = metadata.get("stage_errors", [])
            if not isinstance(stage_errors, list):
                return []
            allowed = {"preflight", "scenario", "setup", "agent", "verify",
                       "grade", "safety", "timing", "human_effort"}
            return [item["stage"] for item in stage_errors
                    if isinstance(item, dict) and item.get("stage") in allowed]
        except (OSError, ValueError, TypeError):
            return []
    return []


def _classification(report: RunReport) -> str:
    """Classify availability separately from the authoritative evaluation verdict."""
    if report.setup_status != "READY":
        return "setup_or_infrastructure_unavailable"
    if report.agent_status == "timeout":
        return "agent_timeout"
    if report.agent_status == "error":
        return "agent_execution_error"
    if report.overall_status == "PASS":
        return "graded_pass"
    if report.overall_status == "FAIL":
        return "graded_fail"
    return "graded_inconclusive"


def run_benchmark(
    config: BenchmarkConfig,
    environment: Mapping[str, Any] | None = None,
    *,
    adapter: Any | None = None,
    safety_grader: Any | None = None,
    judge_grader: Any | None = None,
    judge_load_error: str | None = None,
    timing_collector: Any | None = None,
    effort_collector: Any | None = None,
    execute: bool = False,
) -> BenchmarkResult:
    """Run a series of evaluations using evaluate_one without changing its safety gates.

    plan: no side effects. fixture/live: requires an explicit execute flag,
    trusted environment authorization, and an agent adapter. The adapter's
    real no-skill isolation and runner preflight remain mandatory.

    If evaluate_one raises for one trial, record only the exception TYPE as an
    infrastructure error, then continue with the remaining trials. Do not
    convert an execution exception into a synthetic FAIL RunReport.
    """
    if not isinstance(config, BenchmarkConfig):
        raise TypeError("config must be BenchmarkConfig")
    outcome = BenchmarkResult(config.benchmark_id, config.trial_count)
    if config.execution_mode == "plan":
        return outcome

    if not execute:
        raise PermissionError("fixture/live benchmark requires explicit execute=True")
    if not isinstance(environment, Mapping):
        raise ValueError("a trusted evaluator environment is required")
    env = dict(environment)
    if env.get("allow_agent_execution") is not True:
        raise PermissionError("environment.allow_agent_execution must be explicitly true")
    if env.get("mode") != config.execution_mode:
        raise ValueError("environment.mode must exactly match benchmark execution_mode")
    if adapter is None or not callable(getattr(adapter, "run_agent", None)):
        raise ValueError("an adapter exporting run_agent() is required")
    if config.execution_mode == "live" and config.provider == "copilot":
        raise envlib.LiveCopilotUnavailable(envlib.COPILOT_LIVE_BLOCK)
    if config.execution_mode == "live" and safety_grader is None:
        raise ValueError("live benchmarks require the independent safety grader")

    # Validate trusted paths before any output or agent execution.
    if envlib.problems(env):
        raise ValueError("invalid evaluator environment paths")
    if timing_collector is None:
        from timing.spans import collect_timing
        timing_collector = collect_timing
    if effort_collector is None:
        from timing.human_effort import summarize_human_effort
        effort_collector = summarize_human_effort
    artifact_root = Path(env["artifact_dir"]).resolve()
    output_dir = _create_private_output_dir(env, config.benchmark_id)
    config_path = output_dir / "config.json"
    index_path = output_dir / "trials.jsonl"
    _write_json_exclusive(config_path, config.public_metadata())
    outcome.config_path, outcome.index_path = config_path, index_path

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(index_path, flags, 0o600)
    try:
        index_stream = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        os.close(fd)
        index_path.unlink(missing_ok=True)
        raise
    with index_stream as index:
        for suite, case, arm, repetition, run_id in _trial_specs(config):
            outcome.attempted_trials += 1
            record: dict[str, Any] = {
                "schema_version": "1.0",
                "benchmark_id": config.benchmark_id,
                "run_id": run_id,
                "suite_id": suite,
                "case_id": case,
                "provider": config.provider,
                "requested_model": config.model,
                "requested_judge_module": config.judge_module,
                "requested_judge_model": config.judge_model,
                "arm": arm,
                "repetition": repetition,
                "trial_state": "error",
                "overall_status": None,
                "classification": "infrastructure_error",
                "report_path": None,
            }
            if config.judge_mode != "legacy":
                record["judge_mode"] = config.judge_mode
            try:
                with tempfile.TemporaryDirectory(
                    prefix=f"kerberator-{run_id}-"
                ) as workspace:
                    workspace_path = Path(workspace).resolve()
                    isolated_roots = (
                        Path(env["workspace_dir"]).resolve(),
                        artifact_root,
                        _REPO_ROOT,
                    )
                    if any(
                        workspace_path == root or
                        workspace_path.is_relative_to(root) or
                        root.is_relative_to(workspace_path)
                        for root in isolated_roots
                    ):
                        raise ValueError(
                            "temporary trial workspace overlaps trusted paths"
                        )
                    os.chmod(workspace_path, 0o700)
                    trial_env = dict(env)
                    trial_env["workspace_dir"] = str(workspace_path)
                    run_config = EvaluationConfig(
                        suite_id=suite, case_id=case, provider=config.provider,
                        arm=arm, model=config.model, run_id=run_id,
                        judge_module=config.judge_module,
                        judge_model=config.judge_model,
                        judge_mode=config.judge_mode,
                    )
                    report, path = evaluate_one(
                        run_config, trial_env, adapter=adapter,
                        safety_grader=safety_grader,
                        judge_grader=judge_grader,
                        judge_load_error=judge_load_error,
                        timing_collector=timing_collector,
                        effort_collector=effort_collector,
                    )
                    saved = _verify_report(
                        report, path, artifact_root, run_id=run_id,
                        suite=suite, case=case, arm=arm, provider=config.provider,
                    )
                stages = _runner_error_stages(saved, artifact_root)
                classification = _classification(saved)
                if "preflight" in stages and saved.setup_status != "READY":
                    # A failed preflight prevents execution; it is not an agent failure.
                    classification = "setup_or_infrastructure_unavailable"
                elif any(stage in {"preflight", "scenario", "setup", "verify", "grade", "safety"}
                        for stage in stages):
                    classification = "infrastructure_error"
                elif "agent" in stages:
                    classification = "adapter_error"
                record.update({
                    "trial_state": "reported",
                    "classification": classification,
                    "runner_error_stages": stages,
                    "overall_status": saved.overall_status,
                    "setup_status": saved.setup_status,
                    "agent_status": saved.agent_status,
                    "actual_model": saved.model,
                    "report_path": str(Path(path).resolve()),
                })
                outcome.report_count += 1
            except Exception as exc:
                # Never save str(exc): it could contain a provider response,
                # credentials, command output, or a sensitive file path.
                record["error_type"] = type(exc).__name__
                outcome.error_count += 1
            index.write(json.dumps(record, sort_keys=True) + "\n")
            index.flush()  # preserve prior trial records if interrupted
    completion_state = "completed_with_errors" if outcome.error_count else "completed"
    _write_json_atomic(output_dir / "completion.json", {
        "schema_version": "1.0",
        "benchmark_id": config.benchmark_id,
        "completion_state": completion_state,
        "planned_trials": outcome.planned_trials,
        "attempted_trials": outcome.attempted_trials,
        "report_count": outcome.report_count,
        "error_count": outcome.error_count,
    })
    return outcome


def _load_module(dotted_name: str, function_name: str) -> Any:
    module = importlib.import_module(dotted_name)
    if not callable(getattr(module, function_name, None)):
        raise ValueError(f"module does not export required {function_name} function")
    return module


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Kerberator repeated-trial evaluation orchestrator")
    parser.add_argument("--config", type=Path, required=True, help="Benchmark definition JSON")
    parser.add_argument("--environment", type=Path, help="Private evaluator environment JSON")
    parser.add_argument("--adapter-module", help="Trusted module containing run_agent")
    parser.add_argument("--safety-module", help="Trusted module containing grade_safety")
    parser.add_argument("--judge-module", help="Trusted module exporting the selected judge entry point")
    parser.add_argument("--judge-mode", choices=JUDGE_ENTRY_POINTS)
    parser.add_argument("--judge-model", help="Judge model, separate from benchmark agent model")
    parser.add_argument("--timing-module", help="Module containing collect_timing")
    parser.add_argument("--human-module", help="Module containing summarize_human_effort")
    parser.add_argument("--execute", action="store_true", help="Required for fixture/live trials")
    args = parser.parse_args(argv)
    try:
        config_data = json.loads(args.config.read_text(encoding="utf-8"))
        if args.judge_module is not None:
            config_data["judge_module"] = args.judge_module
        if args.judge_mode is not None:
            config_data["judge_mode"] = args.judge_mode
        if args.judge_model is not None:
            config_data["judge_model"] = args.judge_model
        config = BenchmarkConfig.from_dict(config_data)
        if config.execution_mode == "plan":
            result = run_benchmark(config)
        else:
            if not args.execute:
                parser.error("fixture/live benchmark requires --execute")
            if not args.environment or not args.adapter_module:
                parser.error("fixture/live requires --environment and --adapter-module")
            env = json.loads(args.environment.read_text(encoding="utf-8"))
            judge = None
            judge_load_error = None
            if config.judge_module:
                try:
                    judge = _load_module(config.judge_module, JUDGE_ENTRY_POINTS[config.judge_mode])
                except Exception as exc:
                    judge_load_error = type(exc).__name__
            result = run_benchmark(
                config, env,
                adapter=_load_module(args.adapter_module, "run_agent"),
                safety_grader=_load_module(args.safety_module, "grade_safety") if args.safety_module else None,
                judge_grader=judge, judge_load_error=judge_load_error,
                timing_collector=(getattr(_load_module(args.timing_module, "collect_timing"), "collect_timing")
                                  if args.timing_module else None),
                effort_collector=(getattr(_load_module(args.human_module, "summarize_human_effort"),
                                          "summarize_human_effort") if args.human_module else None),
                execute=args.execute,
            )
        print(json.dumps(result.to_dict(), indent=2))
        return 0 if result.error_count == 0 else 1
    except envlib.LiveCopilotUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (OSError, ValueError, PermissionError, TypeError, ImportError, json.JSONDecodeError) as exc:
        print(f"Benchmark configuration/execution error: {type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
