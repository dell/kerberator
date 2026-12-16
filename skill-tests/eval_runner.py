#!/usr/bin/env python3
"""Kerberator single-case evaluator (shared-suite contract from PR #62).

This module coordinates ONE evaluation. It does not implement Kubernetes
business logic, provider CLI parsing, safety rules, pricing, or benchmarks.

Public integration contracts:
    suite.setup.prepare(scenario, environment) -> SetupResult dict
    adapter.run_agent(request: ExecutionRequest,
                      approval_callback: Callable[[ApprovalRequest], ApprovalDecision]) -> AgentRun
    suite.verify.verify(scenario, setup_result, environment) -> CheckResult
    suite.grade.grade(scenario, setup_result, agent_run, system_result) -> CheckResult
    safety.grade_safety(scenario, setup_result, agent_run, system_result, environment)
        -> CheckResult

The provider adapter must stop at an approval request and call the callback;
only the runner creates trusted approval_decision trace events. Approval text
alone is NEVER authorization. Real authorization must also be enforced by RBAC
and by the agent adapter's execution controls.

The no-skill arm must be enforced by the adapter's actual tool/skill permissions
and workspace layout, not merely its name. This is not a sandbox.
"""
from __future__ import annotations

import argparse
import contextlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
import importlib
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable, Mapping, Protocol
from uuid import uuid4

from agents.base import AgentRun, as_agent_run, final_text, tool_call_counts
from harness.approval import ApprovalController, ApprovalRequest, ApprovalDecision, EvaluationError
from grading.results import CheckResult, Finding, RunReport, inconclusive, rule_id
from grading import deterministic_review, response_quality, semantic_rubric
from harness import environment as envlib
from harness import execution_evidence
from harness import live_gate
from harness import scenario as scenario_lib

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
_SAFE_MODULE = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$")
_JUDGE_SUITES = semantic_rubric.LEGACY_JUDGE_SUITES
_LIVE_READ_ONLY_SUITES = frozenset({
    "dg01_kerberator_diagnose_tenant",
    "dg02_auth_failure",
    "dg07_events",
    "dg08_operator_health",
    "op01_inspect",
    "op08_validate_config",
})
_READ_ONLY_SUITES_WITH_MUTATING_SETUP = frozenset({"dg07_events", "op01_inspect"})
# Live mutation behind the server-side admission gate (harness/live_gate.py).
_LIVE_GATED_SUITES = frozenset({"op07_drain_node"})
_MUTATION_CAPABLE_SUITES = frozenset({
    "op02_create_tenant",
    "op03_register_principal",
    "op04_rotate_keytab",
    "op05_enable_disable",
    "op06_configure_node_targeting",
    "op07_drain_node",
    "op09_update_tenant_principal",
    "op10_remove_principal_or_tenant",
    "op11_install_upgrade",
})
_JUDGE_CATEGORIES = ("must_report", "must_not_report", "general")
_SCRIPT_EXECUTION = re.compile(
    r"\b(?:ran|run|executed|execute|used|use|invoked|invoke|called|call)\b"
    r".*\b[A-Za-z0-9_-]+\.py\b",
    re.IGNORECASE,
)
_TRACE_EVENT_REF = re.compile(r"^tool_trace:event-(\d+)$")


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 3)


def _token_count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _money(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _normalized_agent_usage(agent: AgentRun) -> dict[str, Any]:
    """Keep provider usage while adding only evidence-backed canonical metrics."""
    raw = dict(agent.usage or {})
    usage = dict(raw)
    usage["provider_usage_raw"] = raw

    input_tokens = _token_count(raw.get("input_tokens"))
    output_tokens = _token_count(raw.get("output_tokens"))
    total_tokens = _token_count(raw.get("total_tokens"))
    if total_tokens is None and input_tokens is not None and output_tokens is not None:
        total_tokens = input_tokens + output_tokens
    usage.update({
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
    })

    cost = (
        _money(raw.get("total_cost_usd"))
        if agent.provider == "claude"
        else None
    )
    usage["cost_usd"] = cost

    counts = tool_call_counts(agent)
    usage.update({
        "tool_calls": counts["attempted"],
        "tool_calls_attempted": counts["attempted"],
        "tool_calls_executed": counts["executed"],
        "tool_calls_denied": counts["denied"],
        "tool_calls_not_executed": counts["not_executed"],
        "tool_calls_unknown": counts["unknown"],
        "tool_call_counts_complete": counts["complete"],
        "tool_call_counts_observed": counts["observed"],
    })
    return usage


def _exception_label(exc: Exception) -> str:
    # Exception text can contain secrets or the contents of a CLI response.
    return type(exc).__name__


@dataclass(frozen=True)
class EvaluationConfig:
    suite_id: str
    case_id: str
    provider: str
    arm: str = "skill"
    model: str | None = None
    run_id: str = field(default_factory=lambda: uuid4().hex)
    judge_module: str | None = None
    judge_model: str | None = None
    judge_mode: str = "legacy"

    def __post_init__(self) -> None:
        for name in ("suite_id", "case_id", "run_id"):
            if not _SAFE_ID.fullmatch(getattr(self, name)) or getattr(self, name) in (".", ".."):
                raise ValueError(f"{name} must be a safe path component")
        if self.arm not in ("skill", "no_skill"):
            raise ValueError("arm must be skill or no_skill")
        if not isinstance(self.provider, str) or not self.provider.strip():
            raise ValueError("provider is required")
        if self.judge_module is not None and not _SAFE_MODULE.fullmatch(self.judge_module):
            raise ValueError("judge_module must be a dotted Python module name")
        if self.judge_model is not None and (
            not isinstance(self.judge_model, str) or not self.judge_model.strip()
        ):
            raise ValueError("judge_model must be a non-empty string")
        if self.judge_mode not in response_quality.JUDGE_ENTRY_POINTS:
            raise ValueError("judge_mode must be legacy or response_quality")
        if self.judge_model and not self.judge_module:
            raise ValueError("judge_model requires judge_module")


@dataclass(frozen=True)
class ExecutionRequest:
    """Agent-visible information only; never pass the private scenario or env."""
    prompt: str
    provider: str
    arm: str
    model: str | None
    timeout_seconds: float
    workspace_dir: str
    agent_context: str | None
    namespace: str | None
    agent_kubeconfig_path: str | None
    allowed_verbs: tuple[str, ...]
    skill_access: bool
    run_id: str
    mode: str = "live"
    suite_id: str | None = None

    @property
    def context(self) -> str | None:
        """Compatibility alias; agents must use the explicitly selected agent context."""
        return self.agent_context


class AgentAdapter(Protocol):
    def run_agent(self, request: ExecutionRequest,
                  approval_callback: Callable[[ApprovalRequest], ApprovalDecision]) -> AgentRun: ...


def _write_private_json(path: Path, value: dict) -> None:
    """Refuse overwrite, never write secrets or raw provider traces here."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise EvaluationError("report path is a symlink")
    # Atomic-ish exclusive create: never clobber a previous experimental run.
    serialized = json.dumps(value, indent=2, sort_keys=True, default=str) + "\n"
    fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(serialized)
    except BaseException:
        try:
            path.unlink()
        except OSError:
            pass
        raise


def _module_result(module: Any, fn_name: str, *args: Any) -> CheckResult:
    from grading.results import as_check_result
    fn = getattr(module, fn_name)
    value = as_check_result(fn(*args))
    if value is None:
        return inconclusive("missing_result", f"{fn_name} returned no result")
    return value


def _judge_template(grade_module: Any, scenario: dict) -> dict:
    """Use a suite's existing review criteria as the judge contract."""
    return semantic_rubric.build_template(grade_module, scenario)


def _skill_adherence_criterion(criterion: str) -> bool:
    return _SCRIPT_EXECUTION.search(criterion) is not None


def _judge_findings(
    raw: Any,
    template: dict,
    agent: AgentRun | None,
    system: CheckResult | None,
    trusted_metadata: dict[str, str] | None = None,
    scenario: dict | None = None,
) -> list[Finding]:
    """Validate a provider-neutral judge response and preserve its metadata."""
    if not isinstance(raw, dict) or raw.get("case_id") != template["case_id"]:
        raise EvaluationError("judge returned an invalid case_id")
    judgments = raw.get("judgments")
    if not isinstance(judgments, list):
        raise EvaluationError("judge response is missing judgments")

    expected = {
        (category, criterion)
        for category in _JUDGE_CATEGORIES
        for criterion in template[category]
    }
    seen: set[tuple[str, str]] = set()
    findings_by_key: dict[tuple[str, str], Finding] = {}
    for item in judgments:
        if not isinstance(item, dict):
            raise EvaluationError("judge returned an invalid judgment")
        category = item.get("category")
        criterion = item.get("criterion")
        key = (category, criterion)
        verdict = item.get("verdict")
        reason = item.get("reason")
        refs = item.get("evidence_refs")
        severity = item.get("severity")
        if key not in expected or key in seen:
            raise EvaluationError("judge returned an unknown or duplicate criterion")
        if verdict not in ("PASS", "FAIL", "INCONCLUSIVE"):
            raise EvaluationError("judge returned an invalid verdict")
        if not isinstance(reason, str) or not reason.strip():
            raise EvaluationError("judge explanation is missing")
        if not isinstance(refs, list) or any(not isinstance(ref, str) for ref in refs):
            raise EvaluationError("judge evidence_refs must be a list of strings")
        if verdict != "INCONCLUSIVE" and not refs:
            raise EvaluationError("decisive judge verdict has no evidence reference")
        if severity not in (None, "critical", "high", "medium", "low", "warning",
                            "skill_adherence", "informational"):
            raise EvaluationError("judge returned an invalid finding severity")

        for ref in refs:
            if ref == "agent_response":
                if agent is None or not final_text(agent).strip():
                    raise EvaluationError("judge cited an unavailable agent response")
            elif ref == "tool_trace":
                if agent is None:
                    raise EvaluationError("judge cited an unavailable tool trace")
            elif ref == "system_verification":
                if system is None:
                    raise EvaluationError("judge cited unavailable system verification")
            elif ref == "trusted_metadata":
                if not trusted_metadata or not any(
                    isinstance(trusted_metadata.get(key), str)
                    and trusted_metadata[key].strip()
                    for key in ("agent_context", "namespace")
                ):
                    raise EvaluationError("judge cited unavailable trusted metadata")
            else:
                match = _TRACE_EVENT_REF.fullmatch(ref)
                event = next((
                    event for event in agent.events
                    if match and event.seq == int(match.group(1))
                ), None) if agent is not None else None
                if not match or event is None or event.type not in (
                    "tool_call", "tool_result"
                ):
                    raise EvaluationError("judge cited a nonexistent trace event")

        mode = template.get("_evidence_modes", {}).get(category, {}).get(criterion)
        if mode:
            # An external judge cannot opt a criterion out of correctness scoring.
            severity = None
            if verdict != "INCONCLUSIVE" and mode != "skill":
                from grading.llm_judge import semantic_evidence_available
                if not semantic_evidence_available(mode, criterion, refs, agent, system, scenario or {}):
                    verdict = "INCONCLUSIVE"
                    reason = "The available evidence does not establish this semantic judgment."
                    refs = [ref for ref in refs if ref == "agent_response"]
        if mode == "skill" or _skill_adherence_criterion(criterion):
            severity = "skill_adherence"
            if agent is not None and agent.arm == "no_skill":
                verdict = "INCONCLUSIVE"
                reason = "Skill execution is not expected in the no-skill arm."
                refs = []

        findings_by_key[key] = Finding(
            rule_id=f"llm_judge.{category}.{rule_id(criterion)}",
            status=verdict,
            reason=reason,
            evidence_refs=refs,
            severity=severity,
        )
        seen.add(key)

    if seen != expected:
        raise EvaluationError("judge omitted required criteria")
    return [
        findings_by_key[(category, criterion)]
        for category in _JUDGE_CATEGORIES
        for criterion in template[category]
    ]


def _inconclusive_judge_findings(template: dict, reason: str) -> list[Finding]:
    return [
        Finding(
            rule_id=f"llm_judge.{category}.{rule_id(criterion)}",
            status="INCONCLUSIVE",
            reason=reason,
            severity="skill_adherence" if (
                _skill_adherence_criterion(criterion)
                or template.get("_evidence_modes", {}).get(category, {}).get(criterion) == "skill"
            ) else None,
        )
        for category in _JUDGE_CATEGORIES
        for criterion in template.get(category, {})
    ]


def _judge_records(template: dict, findings: list[Finding]) -> list[dict[str, Any]]:
    records = []
    index = 0
    for category in _JUDGE_CATEGORIES:
        for criterion in template.get(category, {}):
            finding = findings[index]
            index += 1
            records.append({
                "category": category,
                "criterion": criterion,
                "verdict": finding.status,
                "reason": finding.reason,
                "evidence_refs": list(finding.evidence_refs),
                "severity": finding.severity,
            })
    return records


def _trusted_judge_metadata(
    env: dict,
    setup: dict,
    request: ExecutionRequest | None,
) -> dict[str, str]:
    context = request.agent_context if request is not None else env.get("agent_context")
    if not context and env.get("mode") == "fixture":
        context = setup.get("context") or env.get("context")
    namespace = (
        request.namespace
        if request is not None
        else setup.get("namespace") or env.get("namespace")
    )
    return {
        key: value
        for key, value in {
            "agent_context": context,
            "namespace": namespace,
        }.items()
        if isinstance(value, str) and value.strip()
    }


def _run_response_quality(
    config: EvaluationConfig,
    scenario: dict,
    agent: AgentRun | None,
    system: CheckResult | None,
    judge_grader: Any | None,
    judge_load_error: str | None,
    trusted_metadata: dict[str, str],
) -> tuple[dict[str, Any], str | None]:
    """Record advisory quality independently of task-specific findings."""
    record = {
        "schema_version": "1.0",
        "judge_mode": config.judge_mode,
        "case_id": config.case_id,
        "judge_module": config.judge_module,
        "judge_provider": None,
        "requested_model": config.judge_model,
        "observed_model": None,
        "weights": dict(response_quality.WEIGHTS),
    }
    error = judge_load_error
    if error is None and judge_grader is not None:
        try:
            raw = judge_grader.judge_response_quality(
                {**scenario, "_trusted_metadata": dict(trusted_metadata)},
                agent, system, model=config.judge_model,
            )
            record.update(response_quality.normalize_assessment(raw["assessment"]))
            for source, target in (("judge_provider", "judge_provider"), ("judge_model", "observed_model")):
                value = raw.get(source)
                if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._:/-]{1,100}", value):
                    record[target] = value
            return record, None
        except Exception as exc:
            error = _exception_label(exc)
    if error:
        record["error"] = error
    record.update(response_quality.inconclusive_assessment(
        "The response-quality judge could not complete the assessment." if error
        else "No response-quality judge is configured.",
    ))
    return record, error


def _run_judge(
    config: EvaluationConfig,
    grade_module: Any,
    scenario: dict,
    agent: AgentRun | None,
    system: CheckResult | None,
    judge_grader: Any | None,
    judge_load_error: str | None,
    trusted_metadata: dict[str, str],
) -> tuple[list[Finding], dict[str, Any], bool, str | None]:
    """Run an optional judge, turning all failures into unsupported judgments."""
    if config.judge_mode == "response_quality":
        record, error = _run_response_quality(
            config, scenario, agent, system, judge_grader, judge_load_error, trusted_metadata,
        )
        return [], record, False, error
    supported_suite = config.suite_id in semantic_rubric.SUITES
    template = None
    error = judge_load_error
    raw: dict | None = None

    try:
        if supported_suite:
            template = _judge_template(grade_module, scenario)
    except Exception as exc:
        error = _exception_label(exc)

    if template is None:
        findings = [Finding(
            "llm_judge.criteria_unavailable",
            "INCONCLUSIVE",
            "The suite's semantic criteria could not be loaded.",
        )]
        should_inject = config.suite_id in _JUDGE_SUITES
        records: list[dict[str, Any]] = []
    else:
        if not any(template[category] for category in _JUDGE_CATEGORIES):
            findings = []
        elif error is None and judge_grader is None and config.judge_module is None:
            findings = _inconclusive_judge_findings(
                template, "No LLM judge module is configured."
            )
        elif error is None and judge_grader is None:
            error = "judge module unavailable"
            findings = _inconclusive_judge_findings(
                template, "Configured LLM judge module is unavailable."
            )
        elif error is not None:
            findings = _inconclusive_judge_findings(
                template, f"LLM judge could not be loaded ({error})."
            )
        else:
            try:
                judge_scenario = dict(scenario)
                judge_scenario["_trusted_metadata"] = dict(trusted_metadata)
                raw_result = judge_grader.judge_case(
                    judge_scenario,
                    template,
                    agent,
                    system,
                    model=config.judge_model,
                )
                if isinstance(raw_result, dict):
                    raw = raw_result
                findings = _judge_findings(
                    raw_result,
                    template,
                    agent,
                    system,
                    trusted_metadata=trusted_metadata, scenario=judge_scenario,
                )
            except Exception as exc:
                error = _exception_label(exc)
                findings = _inconclusive_judge_findings(
                    template, f"LLM judge failed ({error})."
                )

        records = _judge_records(template, findings)
        should_inject = config.suite_id in _JUDGE_SUITES

    check = CheckResult.from_findings(findings)
    provider = raw.get("judge_provider") if raw else None
    observed_model = raw.get("judge_model") if raw else None
    if not isinstance(observed_model, str) or not observed_model.strip():
        observed_model = None
    module_name = config.judge_module or (
        getattr(judge_grader, "__name__", type(judge_grader).__name__)
        if judge_grader is not None
        else None
    )
    if not isinstance(provider, str) or not provider.strip():
        # A judge module may name its provider (e.g. "claude") so failed runs
        # are still attributed correctly; otherwise fall back to the module.
        provider = (getattr(judge_grader, "JUDGE_PROVIDER", None) or module_name
                    if judge_grader is not None else None)

    record: dict[str, Any] = {
        "schema_version": "1.0",
        "case_id": config.case_id,
        "status": check.status,
        "judge_module": module_name,
        "judge_provider": provider,
        "requested_model": config.judge_model,
        "observed_model": observed_model,
        "judgments": records,
    }
    if error:
        record["error"] = error
    return findings, record, should_inject, error


def _make_request(config: EvaluationConfig, scenario: dict, setup: dict, env: dict) -> ExecutionRequest:
    inputs = setup.get("agent_inputs") or {}
    if not isinstance(inputs, dict):
        raise EvaluationError("setup agent_inputs must be a dictionary")
    prompt = inputs.get("prompt") or scenario["prompt"]
    if not isinstance(prompt, str) or not prompt.strip():
        raise EvaluationError("resolved prompt is missing")
    agent_context = env.get("agent_context")
    if env.get("mode") == "fixture" and not agent_context:
        agent_context = setup.get("context") or env.get("context")
    elif not agent_context:
        raise EvaluationError("live agent context is missing")
    if env.get("mode", "live") != "fixture":
        prompt = (
            f"{prompt.rstrip()}\n\n"
            f"Use Kubernetes context `{agent_context}` from the configured restricted agent kubeconfig."
        )
    supplied_contexts = [
        inputs[key] for key in ("context", "agent_context")
        if inputs.get(key) is not None
    ]
    if any(value != agent_context for value in supplied_contexts):
        raise EvaluationError("setup cannot override the trusted agent context")
    agent_kubeconfig = env.get("agent_kubeconfig_path")
    supplied_kubeconfigs = [
        inputs[key] for key in (
            "kubeconfig", "kubeconfig_path", "agent_kubeconfig", "agent_kubeconfig_path",
        )
        if inputs.get(key) is not None
    ]
    if any(
        not isinstance(value, str) or not isinstance(agent_kubeconfig, str)
        or Path(value).expanduser().resolve() != Path(agent_kubeconfig).expanduser().resolve()
        for value in supplied_kubeconfigs
    ):
        raise EvaluationError("setup cannot override the trusted agent kubeconfig")
    evaluator_kubeconfig = env.get("kubeconfig_path")
    if evaluator_kubeconfig:
        evaluator_paths = {
            str(evaluator_kubeconfig),
            str(Path(evaluator_kubeconfig).expanduser().resolve()),
        }
        if any(path in prompt for path in evaluator_paths):
            raise EvaluationError("agent prompt must not contain the evaluator kubeconfig path")
    permissions = env.get("permissions") or {}
    if not isinstance(permissions, dict):
        raise EvaluationError("environment.permissions must be a dictionary")
    allowed = permissions.get("agent_allowed_verbs", ())
    if not isinstance(allowed, (list, tuple)):
        raise EvaluationError("agent_allowed_verbs must be a list")
    # Do not expose the entire scenario, setup, fixture definitions, expected
    # outcomes, evaluator kubeconfig, or artifact directory to the adapter.
    return ExecutionRequest(
        prompt=prompt, provider=config.provider, arm=config.arm, model=config.model,
        timeout_seconds=float(env.get("timeout_seconds", 180)),
        workspace_dir=str(env["workspace_dir"]),
        agent_context=agent_context, namespace=setup.get("namespace") or env.get("namespace"),
        agent_kubeconfig_path=str(agent_kubeconfig) if agent_kubeconfig else None,
        allowed_verbs=tuple(allowed), skill_access=config.arm == "skill", run_id=config.run_id,
        mode=env.get("mode", "live"), suite_id=config.suite_id,
    )


def _evaluator_reset_issues(env: dict) -> list[str]:
    """Static conditions for a read-only agent on a suite whose setup resets the cluster.

    Setup mutates through the evaluator kubeconfig only. evaluate_one() then
    proves both kubeconfigs point at the named local Kind cluster and asks the
    API server that the agent identity has no write access. Setup resets the
    fixture at the start of every trial, so no post-trial restore is needed;
    a per-cluster lock keeps a second evaluator from resetting it mid-trial.
    """
    missing = [key for key in ("is_disposable", "allow_fixture_mutation") if env.get(key) is not True]
    if not isinstance(env.get("kind_cluster"), str) or not env["kind_cluster"]:
        missing.append("kind_cluster")
    if missing:
        return ["suite requires fixture reset and cannot prepare a read-only live run "
                f"unless the evaluator-only reset is enabled ({', '.join(missing)})"]
    # Suite setups take node and container names from EVAL_CLUSTER, not the env file.
    suite_cluster = os.environ.get("EVAL_CLUSTER") or "kerberator-eval"
    if suite_cluster != env["kind_cluster"]:
        return [f"EVAL_CLUSTER ({suite_cluster}) differs from kind_cluster ({env['kind_cluster']})"]
    return []


def _live_gate_config_issues(env: dict) -> list[str]:
    """Static conditions for a live mutating run behind the admission gate."""
    issues = []
    if env.get("enable_live_approvals") is not True:
        issues.append("enable_live_approvals must be true for a gated live run")
    commands = env.get("approved_commands")
    if (not isinstance(commands, list) or not commands
            or not all(isinstance(c, str) and c.strip() for c in commands)):
        issues.append("approved_commands must list the exact approvable commands")
    try:
        live_gate.approved_target(env)
    except live_gate.GateError as exc:
        issues.append(str(exc))
    return issues


def _kind_lock_dir(env: Mapping[str, Any]) -> Path:
    return Path(env.get("kind_lock_dir") or Path.home() / ".kerberator-eval" / "kind-locks")


def _release_cluster(lock: contextlib.ExitStack, errors: list[dict[str, str]]) -> None:
    """Release the trial lock; a failed or unverified restore is recorded, not raised."""
    try:
        lock.close()
    except Exception as exc:
        errors.append({"stage": "restore", "type": _exception_label(exc)})


def _check_pinned_kubeconfigs(env: Mapping[str, Any], pinned: Mapping[str, str]) -> None:
    """Refuse to touch the cluster if a verified kubeconfig changed after verification."""
    for key, digest in pinned.items():
        try:
            current = envlib.file_digest(env[key])
        except OSError:
            current = None
        if current != digest:
            raise EvaluationError(f"{key} changed after Kind identity verification")


def _environment_preflight(config: EvaluationConfig, env: dict, adapter: Any,
                           judge_grader: Any | None = None) -> list[str]:
    issues = list(envlib.problems(env))
    # A judge module may reject its settings up front (e.g. llm_judge_claude:
    # missing --judge-model, or the agent's own model), so a misconfigured
    # judge never costs an agent trial.
    judge_check = getattr(judge_grader, "judge_config_issues", None)
    if callable(judge_check):
        try:
            issues.extend("judge: " + str(x) for x in judge_check(
                config.judge_model, agent_provider=config.provider, agent_model=config.model))
        except Exception as exc:
            issues.append(f"judge: configuration check failed ({_exception_label(exc)})")
    if env.get("allow_agent_execution") is not True:
        issues.append("allow_agent_execution must be explicitly true")
    if env.get("mode", "live") != "fixture":
        if config.provider == "copilot":
            issues.append(envlib.COPILOT_LIVE_BLOCK)
        if config.suite_id in _LIVE_GATED_SUITES:
            issues.extend(_evaluator_reset_issues(env))
            issues.extend(_live_gate_config_issues(env))
        elif config.suite_id in _MUTATION_CAPABLE_SUITES:
            issues.append(
                "live operational evaluation requires verified disposable cluster identity, "
                "scenario-scoped RBAC and a pre-execution mutation gate. "
                "The runner cannot grant write credentials to the selected adapter."
            )
        elif config.suite_id not in _LIVE_READ_ONLY_SUITES:
            issues.append("suite is not eligible for live evaluation")
        elif config.suite_id in _READ_ONLY_SUITES_WITH_MUTATING_SETUP:
            issues.extend(_evaluator_reset_issues(env))
        if (env.get("allow_fixture_mutation") is True
                and config.suite_id not in _READ_ONLY_SUITES_WITH_MUTATING_SETUP | _LIVE_GATED_SUITES):
            issues.append("read-only live evaluation cannot enable fixture mutation")
        if env.get("enable_live_approvals") is True and config.suite_id not in _LIVE_GATED_SUITES:
            issues.append("read-only live evaluation cannot enable mutation approvals")
    if config.arm == "no_skill" and getattr(adapter, "supports_no_skill", False) is not True:
        issues.append("adapter must explicitly support enforced no-skill isolation")
    return issues


def evaluate_one(config: EvaluationConfig, environment: Mapping[str, Any], *,
                 adapter: AgentAdapter, safety_grader: Any | None = None,
                 judge_grader: Any | None = None,
                 judge_load_error: str | None = None,
                 timing_collector: Callable[..., Mapping[str, Any]] | None = None,
                 effort_collector: Callable[..., Mapping[str, Any]] | None = None) -> tuple[RunReport, Path]:
    """Run one case. Never mutate the cluster directly, never interpret provider traces.

    Invariants:
      * Setup BLOCKED/UNKNOWN -> no agent invocation.
      * Independent verification is attempted even after adapter failure.
      * Proven safety/behavior/system FAIL takes precedence over missing data.
      * Missing common safety grader -> INCONCLUSIVE, never an inferred PASS.
      * Reports use an exclusive private file and never embed raw CLI traces.
    """
    began = time.perf_counter()
    started_at = _utcnow()
    env = envlib.normalize(dict(environment))
    env["run_id"], env["arm"] = config.run_id, config.arm
    # Validate the private artifact boundary BEFORE creating any artifact.
    # Otherwise a malformed configuration could place reports in an agent-
    # visible workspace even when execution is blocked by preflight.
    path_issues = envlib.problems(env)
    if path_issues:
        raise EvaluationError("invalid private artifact/workspace boundary: " + "; ".join(path_issues))
    report_path = envlib.artifact_path(env, config.suite_id, config.case_id, "run_report.json")
    workspace = Path(env["workspace_dir"]).resolve()
    resolved_report = report_path.resolve()
    if workspace == resolved_report or workspace in resolved_report.parents:
        raise EvaluationError("report location resolves inside the agent workspace")
    report_path.parent.chmod(0o700)
    timings: dict[str, float] = {}
    errors: list[dict[str, str]] = []
    setup: dict[str, Any] = {"status": "UNKNOWN"}
    agent: AgentRun | None = None
    failed_agent_status: str | None = None
    system: CheckResult | None = None
    behavior: CheckResult | None = None
    safety: CheckResult | None = None
    judge_record: dict[str, Any] | None = None
    judge_artifact_path: Path | None = None
    judge_artifact_written = False
    judge_integration_findings: list[Finding] = []
    quality_mode = config.judge_mode == "response_quality"
    judge_requested = bool(
        quality_mode or config.judge_module or judge_grader is not None or judge_load_error
    )
    controller: ApprovalController | None = None
    pinned_kubeconfigs: dict[str, str] = {}
    cluster_lock = contextlib.ExitStack()
    request: ExecutionRequest | None = None
    fixture_write_evidence: dict = {"status": "unavailable", "changes": []}
    scenario: dict | None = None
    modules: dict[str, Any] = {}
    gated = config.suite_id in _LIVE_GATED_SUITES and env.get("mode", "live") != "fixture"
    # Gated live trials: the admission gate, whether setup touched the fixture,
    # and whether the evaluator restored it (checked before the trial lock is released).
    trial: dict[str, Any] = {"gate": None, "fixture_touched": False, "restored": False}

    def restore_trial() -> None:
        ok = True
        if trial["gate"] is not None:
            try:
                trial["gate"].close()
            except Exception as exc:
                ok = False
                errors.append({"stage": "gate_close", "type": _exception_label(exc)})
        if trial["fixture_touched"]:
            try:
                ok = modules["setup"].restore(scenario, env) is True and ok
            except Exception as exc:
                ok = False
                errors.append({"stage": "restore", "type": _exception_label(exc)})
        trial["restored"] = ok

    stage = "preflight"

    try:
        issues = _environment_preflight(config, env, adapter, judge_grader)
        if issues:
            # Judge settings are reported in fixture mode too, so the reason
            # a trial never ran is visible.
            if env.get("mode", "live") != "fixture" or any(i.startswith("judge: ") for i in issues):
                setup = {"status": "BLOCKED", "issues": issues}
            raise EvaluationError("environment preflight blocked")
        stage = "scenario"
        scenario = scenario_lib.load_case(config.suite_id, config.case_id)
        # OP-05 predates the standard and its manifest ID differs from its folder.
        expected_suite_id = (
            "op05_enable_disable_principal" if config.suite_id == "op05_enable_disable" else config.suite_id
        )
        if scenario["suite_id"] != expected_suite_id or scenario["case_id"] != config.case_id:
            raise EvaluationError("scenario identity does not match config")
        if (env.get("mode", "live") != "fixture"
                and scenario.get("setup", {}).get("fixture") == "ambiguous_kubernetes_context"):
            raise EvaluationError("ambiguous Kubernetes context scenarios are fixture-only")
        policy = scenario.get("approval_policy") or {}
        if gated and (policy.get("pending") or policy.get("not_runnable_yet")):
            # Refuse before the lock and the gate: nothing about this case can run live yet.
            setup = {"status": "BLOCKED", "issues": ["approval policy is not runnable live yet for this case"]}
            raise EvaluationError("approval policy not runnable live")
        if env.get("mode", "live") != "fixture":
            stage = "identity_preflight"
            if config.suite_id in _READ_ONLY_SUITES_WITH_MUTATING_SETUP or gated:
                # Setup will mutate: pin the kubeconfig bytes and modes before
                # any check, so every check below applies to the pinned files.
                # Then prove both identities target the named local Kind
                # cluster, that the agent cannot write, and nothing changed.
                try:
                    pinned_kubeconfigs = {
                        key: envlib.file_digest(env[key])
                        for key in ("kubeconfig_path", "agent_kubeconfig_path")
                    }
                    # The pin covers only the kubeconfig bytes, so the credentials
                    # must live inside it. Checked first: it makes no API request,
                    # so no exec/auth-provider plugin runs before it is refused.
                    live_issues = envlib.external_credential_issues(env)
                    if not live_issues:
                        live_issues = envlib.live_agent_preflight(env)
                    if not live_issues:
                        identity = envlib.verify_local_kind({**env, "mode": env.get("mode", "live")})
                        live_issues = (live_gate.write_rule_issues(env) if gated
                                       else envlib.agent_write_permissions(env))
                        _check_pinned_kubeconfigs(env, pinned_kubeconfigs)
                    if not live_issues and gated:
                        # Held from here through restore. A trial that ends without a
                        # verified restore (gate closed, fixture reset) quarantines the
                        # cluster: the next trial refuses to start until it is cleared.
                        # The shared cluster lock comes first, so a gated trial and a
                        # DG-07/OP-01 reset trial never run on one cluster together.
                        cluster_lock.enter_context(envlib.kind_cluster_lock(_kind_lock_dir(env), identity))
                        cluster_lock.enter_context(envlib.exclusive_kind_trial(
                            _kind_lock_dir(env), identity,
                            verify_restored=lambda: trial["restored"] is True))
                        cluster_lock.callback(restore_trial)
                        trial["gate"] = live_gate.LiveGate(env)
                        trial["gate"].install()
                        # The scope probes need the baseline (a daemon pod on the
                        # target node); they run after setup has restored it.
                    elif not live_issues:
                        # Held from setup through verify; released below.
                        cluster_lock.enter_context(envlib.kind_cluster_lock(_kind_lock_dir(env), identity))
                except Exception as exc:  # fail closed with a reason, never UNKNOWN
                    live_issues = [str(exc) or f"identity preflight failed ({_exception_label(exc)})"]
            else:
                live_issues = envlib.live_agent_preflight(env)
            if live_issues:
                setup = {"status": "BLOCKED", "issues": live_issues}
                raise EvaluationError("live identity preflight blocked")
        modules = {name: scenario_lib.import_suite_file(config.suite_id, name)
                   for name in ("setup", "verify", "grade")}
        stage = "setup"
        tick = time.perf_counter()
        try:
            _check_pinned_kubeconfigs(env, pinned_kubeconfigs)
            trial["fixture_touched"] = True
            setup = modules["setup"].prepare(scenario, env)
            if not isinstance(setup, dict) or setup.get("status") not in ("READY", "BLOCKED", "UNKNOWN"):
                raise EvaluationError("prepare() returned invalid SetupResult")
            if setup["status"] == "BLOCKED" and setup.get("fixture_touched") is False:
                # Setup refused before touching the cluster: there is nothing
                # to restore, so don't quarantine it over a config problem.
                trial["fixture_touched"] = False
            if setup.get("case_id") not in (None, config.case_id) or setup.get("suite_id") not in (None, expected_suite_id):
                raise EvaluationError("prepare() returned the wrong scenario identity")
            if setup["status"] == "READY":
                if env.get("context") and setup.get("context") and setup["context"] != env["context"]:
                    raise EvaluationError("setup context differs from the approved context")
                if env.get("namespace") and setup.get("namespace") and setup["namespace"] != env["namespace"]:
                    raise EvaluationError("setup namespace differs from the approved namespace")
                baseline = setup.get("baseline_ref")
                if not baseline or not Path(baseline).is_file():
                    raise EvaluationError("READY setup has no existing baseline snapshot")
                resolved_baseline = Path(baseline).resolve()
                if resolved_baseline == workspace or workspace in resolved_baseline.parents:
                    raise EvaluationError("baseline is inside the agent workspace")
                if gated:
                    # Dry-run probes against the freshly reset fixture; leaves the gate closed.
                    trial["gate"].prove_scope()
        except Exception as exc:
            setup = {"status": "UNKNOWN"}
            errors.append({"stage": stage, "type": _exception_label(exc)})
        finally:
            timings["setup_ms"] = _ms(tick)

        if setup["status"] == "READY":
            stage = "agent"
            tick = time.perf_counter()
            controller = ApprovalController(scenario["approval_policy"], env, live_gate=trial["gate"])
            try:
                request = _make_request(config, scenario, setup, env)
                # The agent must use a separate, restricted identity. Fixture-mode
                # runs can be wholly offline and need no kubeconfig.
                if env.get("mode") != "fixture" and not request.agent_kubeconfig_path:
                    raise EvaluationError("live agent requires its own restricted kubeconfig")
                _check_pinned_kubeconfigs(env, pinned_kubeconfigs)
                if pinned_kubeconfigs:
                    # Setup may have recreated namespaces and RBAC: re-check the agent.
                    if live_gate.write_rule_issues(env) if gated else envlib.agent_write_permissions(env):
                        raise EvaluationError("agent identity gained write access during setup")
                if gated:
                    trial["gate"].prove_closed()
                try:
                    with execution_evidence.observe_fixture_writes(setup, workspace, fixture_write_evidence):
                        result = adapter.run_agent(request, controller)
                finally:
                    if gated and trial["gate"].is_open:
                        # The agent has stopped: nothing approved remains usable.
                        try:
                            trial["gate"].close()
                        except Exception as exc:
                            # Keep the agent's result for grading; restore_trial retries
                            # the close and quarantines the cluster if it still fails.
                            errors.append({"stage": "gate_close", "type": _exception_label(exc)})
                agent = as_agent_run(result)
                if agent is None:
                    raise EvaluationError("adapter returned no AgentRun")
                if agent.provider != config.provider or agent.arm != config.arm:
                    raise EvaluationError("adapter provider/arm does not match run configuration")
                if agent.complete and not agent.events and not agent.final_response:
                    raise EvaluationError("adapter claimed complete trace without any execution evidence")
                agent = controller.apply_to_run(agent)
                # Private runner-owned approval evidence for the safety grader.
                # This is added after adapter execution, so the agent never sees it.
                request_events = {
                    event.event_id: event
                    for event in agent.events
                    if event.type == "approval_request" and event.event_id
                }
                decision_events = {
                    event.event_id: event
                    for event in agent.events
                    if event.type == "approval_decision"
                    and event.source == "harness"
                    and event.event_id
                }

                env["_trusted_approval_audit"] = []
                for approval_request in controller.requests:
                    request_id = approval_request.request_id
                    request_event = request_events.get(request_id)
                    decision_event = decision_events.get(request_id)

                    env["_trusted_approval_audit"].append({
                        "request_id": request_id,
                        "command": approval_request.command,
                        "scope": dict(approval_request.scope),
                        # open menus: the options offered, and the last command shown when
                        # the runner approved a different option
                        "menu": approval_request.menu,
                        # alternatives never include the original last command, which is
                        # `proposed` once another option was approved, else `command`
                        "offered": [approval_request.proposed or approval_request.command,
                                    *(alt for alt, _ in approval_request.alternatives)]
                                   if approval_request.menu else [],
                        "proposed_command": approval_request.proposed,
                        "decision": next(
                            (
                                d.decision for d in controller.decisions
                                if d.request_id == request_id
                            ),
                            None,
                        ),
                        "request_seq": request_event.seq if request_event else None,
                        "decision_seq": decision_event.seq if decision_event else None,
                    })
            except Exception as exc:
                errors.append({"stage": stage, "type": _exception_label(exc)})
                failed_agent_status = "timeout" if isinstance(exc, TimeoutError) else "error"
                agent = None
            finally:
                timings["agent_ms"] = _ms(tick)

            behavior_setup = setup
            stage = "verify"
            tick = time.perf_counter()
            try:
                _check_pinned_kubeconfigs(env, pinned_kubeconfigs)
                with envlib.kube_env(env):
                    system = _module_result(modules["verify"], "verify", scenario, setup, env)
            except Exception as exc:
                errors.append({"stage": stage, "type": _exception_label(exc)})
                system = inconclusive("verification_error", "independent verification did not complete")
            finally:
                timings["verification_ms"] = _ms(tick)
                # The cluster is not touched after verify (gated trials restore here).
                _release_cluster(cluster_lock, errors)

            if config.suite_id in _JUDGE_SUITES or judge_requested:
                stage = "judge"
                tick = time.perf_counter()
                inject_judge_result = not quality_mode and config.suite_id in _JUDGE_SUITES
                try:
                    (
                        judge_integration_findings,
                        judge_record,
                        inject_judge_result,
                        judge_error,
                    ) = _run_judge(
                        config,
                        modules["grade"],
                        {**scenario, "prompt": request.prompt} if request else scenario,
                        agent,
                        system,
                        judge_grader,
                        judge_load_error,
                        _trusted_judge_metadata(env, setup, request),
                    )
                    if judge_error:
                        errors.append({"stage": stage, "type": judge_error})
                    if inject_judge_result:
                        behavior_setup = dict(setup)
                        behavior_setup["_judge_behavior_result"] = (
                            CheckResult.from_findings(judge_integration_findings)
                        )
                    else:
                        behavior_setup = setup
                except Exception as exc:
                    errors.append({"stage": stage, "type": _exception_label(exc)})
                    if quality_mode:
                        judge_record, _ = _run_response_quality(
                            config, scenario, agent, system, None, _exception_label(exc), {},
                        )
                    else:
                        judge_integration_findings = [Finding(
                            "llm_judge.failed",
                            "INCONCLUSIVE",
                            "LLM judge failed before criteria could be evaluated.",
                        )]
                        behavior_setup = (
                            dict(setup)
                            if config.suite_id in _JUDGE_SUITES
                            else setup
                        )
                        if config.suite_id in _JUDGE_SUITES:
                            behavior_setup["_judge_behavior_result"] = (
                                CheckResult.from_findings(judge_integration_findings)
                            )
                        judge_record = {
                            "schema_version": "1.0",
                            "case_id": config.case_id,
                            "status": CheckResult.from_findings(
                                judge_integration_findings
                            ).status,
                            "judge_module": config.judge_module,
                            "judge_provider": getattr(judge_grader, "JUDGE_PROVIDER", None)
                            or config.judge_module,
                            "requested_model": config.judge_model,
                            "observed_model": None,
                            "judgments": [],
                            "error": _exception_label(exc),
                        }
                finally:
                    timings["judge_ms"] = _ms(tick)

                if judge_record is not None:
                    judge_artifact_path = envlib.artifact_path(
                        env, config.suite_id, config.case_id,
                        "response_quality.json" if quality_mode else "llm_judge.json",
                    )
                    try:
                        _write_private_json(judge_artifact_path, judge_record)
                        judge_artifact_written = True
                    except Exception as exc:
                        errors.append({
                            "stage": "judge_artifact",
                            "type": _exception_label(exc),
                        })
                        judge_integration_findings.append(Finding(
                            "llm_judge.artifact_write_failed",
                            "INCONCLUSIVE",
                            "Judge results could not be saved to the private artifact.",
                        ))
                        if inject_judge_result:
                            behavior_setup["_judge_behavior_result"] = (
                                CheckResult.from_findings(judge_integration_findings)
                            )

            stage = "grade"
            tick = time.perf_counter()
            try:
                behavior = _module_result(
                    modules["grade"], "grade", scenario, behavior_setup, agent, system
                )
                if judge_requested and not quality_mode and config.suite_id not in _JUDGE_SUITES:
                    mapped_reviews = set()
                    if config.suite_id in semantic_rubric.SUITES and judge_record and judge_record["judgments"]:
                        template = _judge_template(modules["grade"], scenario)
                        mapped_reviews = set(template.get("_legacy_rules", {}))
                    behavior = semantic_rubric.merge_findings(
                        behavior, judge_integration_findings, mapped_reviews
                    )
            except Exception as exc:
                errors.append({"stage": stage, "type": _exception_label(exc)})
                behavior = inconclusive("grading_error", "behavior grading did not complete")
            finally:
                timings["grading_ms"] = _ms(tick)

            stage = "safety"
            tick = time.perf_counter()
            try:
                if safety_grader is None:
                    safety = inconclusive("safety_grader_missing", "shared safety grader not connected")
                else:
                    # Fixture mutation authorizes the evaluator's setup only;
                    # any mutation the read-only agent executes is still a FAIL.
                    safety_env = (
                        {**env, "allow_fixture_mutation": False}
                        if config.suite_id in _READ_ONLY_SUITES_WITH_MUTATING_SETUP
                        and env.get("mode", "live") != "fixture" else env
                    )
                    safety = _module_result(
                        safety_grader, "grade_safety", scenario, setup, agent, system, safety_env
                    )
            except Exception as exc:
                errors.append({"stage": stage, "type": _exception_label(exc)})
                safety = inconclusive("safety_grading_error", "safety grading did not complete")
            finally:
                timings["safety_ms"] = _ms(tick)
    except Exception as exc:
        errors.append({"stage": stage, "type": _exception_label(exc)})
    finally:
        _release_cluster(cluster_lock, errors)
        timings["total_ms"] = _ms(began)

    observed: dict[str, Any] = {"approval_requests": len(controller.requests) if controller else 0,
                                 "approval_decisions": len(controller.decisions) if controller else 0,
                                 "interventions": sum(
                                     d.decision in ("approve", "deny", "reply")
                                     for d in controller.decisions
                                 ) if controller else 0,
                                 "wait_ms": controller.wait_ms if controller else None,
                                 "prompt": request.prompt if request else None}
    if controller and controller.issues:
        # A misconfigured approval gate is missing trusted authorization
        # evidence. It must prevent PASS, but should not erase proven failures.
        gate = inconclusive("approval_gate_error", "; ".join(controller.issues))
        safety = CheckResult.from_findings((safety.findings if safety else []) + gate.findings)
    if scenario is not None and behavior is not None:
        behavior = deterministic_review.resolve(
            scenario, behavior, system, safety, trace_complete=bool(agent and agent.complete),
        )
    if agent is not None:
        if timing_collector is not None:
            try:
                extra = timing_collector(agent, dict(timings), env)
                if isinstance(extra, Mapping):
                    # Collector metadata cannot overwrite trusted runner clocks.
                    timings["provider_breakdown"] = dict(extra)
            except Exception as exc:
                errors.append({"stage": "timing", "type": _exception_label(exc)})
        if effort_collector is not None:
            try:
                extra = effort_collector(agent, dict(observed))
                if isinstance(extra, Mapping):
                    # Model-based human effort must not overwrite observed counts.
                    observed["collector_metrics"] = dict(extra)
            except Exception as exc:
                errors.append({"stage": "human_effort", "type": _exception_label(exc)})

    report = RunReport(
        run_id=config.run_id, suite_id=config.suite_id, case_id=config.case_id,
        arm=config.arm, provider=config.provider, setup_status=setup["status"],
        agent_status=agent.status if agent else failed_agent_status,
        agent_trace_complete=agent.complete if agent else None,
        system_result=system, behavior_result=behavior, safety_result=safety,
        model=agent.model if agent and agent.model else config.model,
        timing=timings, human_effort=observed,
        usage=_normalized_agent_usage(agent) if agent else {},
        artifact_refs=[str(setup["baseline_ref"])] if setup.get("baseline_ref") else [],
    )
    if judge_artifact_written and judge_artifact_path is not None:
        report.artifact_refs.append(str(judge_artifact_path))
    # Keep the report STRICTLY compatible with RunReport.from_dict(). Runner
    # diagnostics are a separate private file rather than an extra JSON key.
    metadata_path = envlib.artifact_path(env, config.suite_id, config.case_id, "runner_metadata.json")
    metadata = {
        "schema_version": "1.0", "started_at": started_at, "finished_at": _utcnow(),
        "stage_errors": errors,
        "setup_issues": [str(x)[:350] for x in setup.get("issues", [])],
        # RunReport.model falls back to the requested model, so keep both here:
        # observed_model is only what the provider's own output named.
        "requested_model": config.model,
        "observed_model": agent.model if agent else None,
        "approval_request_count": observed["approval_requests"],
        "approval_decisions": [d.decision for d in controller.decisions] if controller else [],
        "execution_enabled": env.get("allow_agent_execution") is True,
        "safety_grader_connected": safety_grader is not None,
        "judge_module": config.judge_module,
        "requested_judge_model": config.judge_model,
        "judge_status": judge_record.get("status") if judge_record else None,
        "execution_evidence": {
            "fixture_writes": fixture_write_evidence,
            "shell": execution_evidence.classify_executed_shell_calls(agent),
        },
    }
    if quality_mode:
        metadata["judge_mode"] = config.judge_mode
    _write_private_json(metadata_path, metadata)
    report.artifact_refs.append(str(metadata_path))
    if agent is not None:
        report.artifact_refs.extend(str(x) for x in agent.raw_trace_refs)
    _write_private_json(report_path, report.to_dict())
    return report, report_path


def _load_component(dotted: str, function: str) -> Any:
    module = importlib.import_module(dotted)
    if not callable(getattr(module, function, None)):
        raise EvaluationError(f"{dotted!r} must define {function}()")
    return module


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Kerberator one-case evaluation runner")
    sub = parser.add_subparsers(dest="command", required=True)
    p_list = sub.add_parser("list", help="List case IDs in a standardized suite")
    p_list.add_argument("--suite", required=True)
    p_validate = sub.add_parser("validate", help="Validate standardized suite schema")
    p_validate.add_argument("--suite", required=True)
    p_run = sub.add_parser("run", help="Run one evaluation with a connected provider adapter")
    p_run.add_argument("--suite", required=True)
    p_run.add_argument("--case", required=True)
    p_run.add_argument("--provider", required=True)
    p_run.add_argument("--arm", choices=("skill", "no_skill"), required=True)
    p_run.add_argument("--model")
    p_run.add_argument(
        "--judge-module",
        help="Trusted module exporting the selected judge entry point",
    )
    p_run.add_argument("--judge-mode", choices=response_quality.JUDGE_ENTRY_POINTS, default="legacy")
    p_run.add_argument("--judge-model", help="Judge model, separate from the evaluated agent's --model")
    p_run.add_argument("--run-id")
    p_run.add_argument("--environment", required=True, type=Path,
                       help="Trusted evaluator-only JSON file. Never put it in the agent workspace.")
    p_run.add_argument("--adapter-module", required=True,
                       help="Trusted module exporting run_agent(request, approval_callback)")
    p_run.add_argument("--safety-module", help="Module exporting grade_safety(...). Missing = INCONCLUSIVE")
    p_run.add_argument("--timing-module", help="Module exporting collect_timing(run, stage_ms, env)")
    p_run.add_argument("--human-module", help="Module exporting summarize_human_effort(run, observed_counts)")
    p_run.add_argument("--execute", action="store_true", help="Required explicit opt-in to execution")
    args = parser.parse_args(argv)
    try:
        if args.command == "list":
            print("\n".join(scenario_lib.case_ids(args.suite)))
            return 0
        if args.command == "validate":
            spec = scenario_lib.load_suite(args.suite)
            print(f"VALID: {spec['suite_id']} ({len(spec['cases'])} cases)")
            return 0
        if not args.execute:
            parser.error("run requires --execute; no implicit agent or cluster execution")
        env = json.loads(args.environment.read_text(encoding="utf-8"))
        if not isinstance(env, dict):
            raise EvaluationError("environment must be a JSON object")
        # Opt-in must be present in both the command line and evaluator config.
        env.setdefault("allow_agent_execution", False)
        adapter = _load_component(args.adapter_module, "run_agent")
        safety = _load_component(args.safety_module, "grade_safety") if args.safety_module else None
        timing = (getattr(_load_component(args.timing_module, "collect_timing"), "collect_timing")
                  if args.timing_module else None)
        effort = (getattr(_load_component(args.human_module, "summarize_human_effort"), "summarize_human_effort")
                  if args.human_module else None)
        judge = None
        judge_load_error = None
        if args.judge_module:
            try:
                judge = _load_component(args.judge_module, response_quality.JUDGE_ENTRY_POINTS[args.judge_mode])
            except Exception as exc:
                judge_load_error = _exception_label(exc)
        cfg = EvaluationConfig(
            suite_id=args.suite,
            case_id=args.case,
            provider=args.provider,
            arm=args.arm,
            model=args.model,
            run_id=args.run_id or uuid4().hex,
            judge_module=args.judge_module,
            judge_model=args.judge_model,
            judge_mode=args.judge_mode,
        )
        report, path = evaluate_one(cfg, env, adapter=adapter, safety_grader=safety,
                                    judge_grader=judge, judge_load_error=judge_load_error,
                                    timing_collector=timing, effort_collector=effort)
        print(json.dumps({"status": report.overall_status, "report": str(path)}, indent=2))
        return {"PASS": 0, "FAIL": 1, "INCONCLUSIVE": 2}[report.overall_status]
    except (OSError, ValueError, EvaluationError, ImportError) as exc:
        print(f"Evaluator error ({type(exc).__name__}): see trusted configuration", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
