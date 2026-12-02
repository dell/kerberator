"""Measure human involvement in an agent evaluation run.

The public entry point is summarize_human_effort(run, observed_counts) -> dict.
The eval_runner calls this after the agent finishes and places the return
value under report.human_effort["collector_metrics"]. It cannot overwrite the
runner's trusted observed counts (approval_requests, approval_decisions).

The output separates observed counts (from the trace) from estimated values
(computed using calibration constants). Estimated values are nested under
an "estimated" key so it's structurally impossible to confuse the two.
"""
from __future__ import annotations

from typing import Any

from timing._helpers import load_constants, ms_between, parse_iso


# ---------------------------------------------------------------------------
# Duck-typing helpers -- work with both AgentRun dataclasses and plain dicts
# ---------------------------------------------------------------------------

def _get(obj: Any, key: str, default: Any = None) -> Any:
    """Read a field from either a dict or a dataclass/object."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _events(run: Any) -> list[Any]:
    """Extract the events list from an AgentRun or dict, defaulting to []."""
    raw = _get(run, "events", [])
    return list(raw) if raw else []


# ---------------------------------------------------------------------------
# Event counters -- each counts a specific type of human-relevant event
# ---------------------------------------------------------------------------

def _count_approval_requests(events: list[Any]) -> int:
    """Count how many times the agent asked for approval to run a command."""
    return sum(1 for e in events if _get(e, "type") == "approval_request")


def _count_human_decisions(events: list[Any]) -> int:
    """Count approval_decision events where the human actively decided.

    Only approve, deny, and reply count -- these require human attention.
    Withhold is excluded because the harness silently drops the request
    without bothering the human (zero human cost).
    """
    count = 0
    for e in events:
        if _get(e, "type") != "approval_decision":
            continue
        decision = _get(e, "decision")
        # Only active decisions count as human effort
        if decision in ("approve", "deny", "reply"):
            count += 1
    return count


def _count_manual_interventions(events: list[Any]) -> int:
    """Count trusted user_message events (corrections and clarifications).

    Only source="harness" events count -- these are verified to come from
    the trusted evaluation harness, not from the agent claiming the user
    said something.
    """
    return sum(1 for e in events
               if _get(e, "type") == "user_message"
               and _get(e, "source") == "harness")


def _count_corrective_actions(events: list[Any]) -> int:
    """Count user_message events in the resumed phase (post-problem corrections).

    A subset of manual interventions. These specifically occur after the agent
    was resumed from a problem (phase="resumed"), meaning the human had to
    diagnose what went wrong and type a correction. More expensive than a
    simple clarification during initial execution.
    """
    return sum(1 for e in events
               if _get(e, "type") == "user_message"
               and _get(e, "source") == "harness"
               and _get(e, "phase") == "resumed")


# ---------------------------------------------------------------------------
# Observed timing from approval events
# ---------------------------------------------------------------------------

def _measure_approval_wait_ms(events: list[Any]) -> float | None:
    """Sum of observed time between approval_request and approval_decision pairs.

    Walks events in order, pairing each request with its next decision.
    Returns None (not 0) if no pairs had valid timestamps -- per the
    missing_value_convention in constants.json.
    """
    total: float = 0.0
    found_any = False
    pending_request: Any = None  # the request waiting for a decision

    for e in events:
        etype = _get(e, "type")
        if etype == "approval_request":
            pending_request = e
        elif etype == "approval_decision" and pending_request is not None:
            # Try to measure the wait between this pair
            start = parse_iso(_get(pending_request, "timestamp"))
            end = parse_iso(_get(e, "timestamp"))
            gap = ms_between(start, end)
            if gap is not None:
                total += gap
                found_any = True
            pending_request = None

    # None means "couldn't measure", not "zero wait"
    return total if found_any else None


# ---------------------------------------------------------------------------
# Estimation helpers -- uses calibration constants from constants.json
# ---------------------------------------------------------------------------

def _estimate_prompt_time_ms(events: list[Any], constants: dict) -> float | None:
    """Estimate how long it took the human to type the initial prompt.

    Finds the first user_message event (the prompt), counts its words,
    and divides by the typing speed constant (words_per_ms).
    Returns None if there's no prompt in the trace.
    """
    for e in events:
        if _get(e, "type") == "user_message" and _get(e, "source") == "harness":
            text = (_get(e, "text") or "").strip()
            if not text:
                continue
            word_count = len(text.split())
            # words_per_ms = 0.05 means 50 words/min; invert to get ms/word
            words_per_ms = constants.get("calibration_constants", {}).get("prompt_words_per_ms", 0.05)
            if words_per_ms <= 0:
                return None
            return word_count / words_per_ms
    # No prompt found in the trace
    return None


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def summarize_human_effort(run: Any,
                           observed_counts: dict[str, Any]) -> dict[str, Any]:
    """Compute human-effort metrics from an AgentRun trace.

    Parameters
    ----------
    run : AgentRun or dict
        The normalized agent execution record with events.
    observed_counts : dict
        Runner's own counts: {"approval_requests": int, "approval_decisions": int}.
        These come from the ApprovalController and are the trusted source.

    Returns
    -------
    dict
        Human-effort metrics stored under RunReport.human_effort["collector_metrics"].
        Observed counts are from the trace. Estimated values use calibration
        constants and are nested under the "estimated" key.
    """
    constants = load_constants()
    cal = constants.get("calibration_constants", {})
    events = _events(run)
    # Sort by seq (trusted occurrence order) for consistent pairing
    events.sort(key=lambda e: _get(e, "seq", 0))

    # -----------------------------------------------------------------------
    # Observed counts -- derived directly from trace events
    # -----------------------------------------------------------------------
    approval_requests = _count_approval_requests(events)
    human_decisions = _count_human_decisions(events)
    interventions = _count_manual_interventions(events)
    corrections = _count_corrective_actions(events)
    observed_wait = _measure_approval_wait_ms(events)

    # -----------------------------------------------------------------------
    # Cross-check with runner's trusted counts
    # The runner's ApprovalController is the authoritative source. If our
    # trace-based count disagrees, we use the runner's number and note it.
    # -----------------------------------------------------------------------
    runner_requests = observed_counts.get("approval_requests")
    runner_decisions = observed_counts.get("approval_decisions")
    trust_note: str | None = None

    if runner_requests is not None and runner_requests != approval_requests:
        trust_note = (f"Trace counted {approval_requests} approval_requests but "
                      f"runner observed {runner_requests}; using runner count")
        approval_requests = runner_requests
    if runner_decisions is not None and runner_decisions != human_decisions:
        note = (f"Trace counted {human_decisions} decisions but "
                f"runner observed {runner_decisions}; using runner count")
        trust_note = note if trust_note is None else f"{trust_note}; {note}"
        human_decisions = runner_decisions

    # -----------------------------------------------------------------------
    # Estimated values -- computed from counts * calibration constants
    # These implement the T_human formula from time-savings-measurement.md:
    #   T_human = t_prompt + sum(approvals)*t_approve + sum(clarifications)*t_answer
    #             + sum(corrections)*t_correct + t_review
    # -----------------------------------------------------------------------
    prompt_time = _estimate_prompt_time_ms(events, constants)

    # Review time: always charged once per run (someone has to read the output)
    review_time = float(cal.get("review_ms", 10000))

    # Approval handling: each approval request costs ~15s of human attention
    approval_handling = float(approval_requests) * float(cal.get("approval_decision_ms", 15000))

    # Corrections: each post-problem correction costs ~45s
    correction_time = float(corrections) * float(cal.get("correction_ms", 45000))

    # Clarifications: interventions that aren't corrections cost ~30s each
    clarifications = max(0, interventions - corrections)
    clarification_time = float(clarifications) * float(cal.get("clarification_answer_ms", 30000))

    # Total = sum of all estimated components
    components = [review_time, approval_handling, correction_time, clarification_time]
    if prompt_time is not None:
        components.append(prompt_time)
    total_estimated = sum(components)

    # -----------------------------------------------------------------------
    # Build the result dict
    # -----------------------------------------------------------------------
    result: dict[str, Any] = {
        # --- Observed (from trace events) ---
        "approval_request_count": approval_requests,
        "human_decision_count": human_decisions,
        "manual_intervention_count": interventions,
        "manual_corrective_action_count": corrections,
        "observed_approval_wait_ms": round(observed_wait, 2) if observed_wait is not None else None,

        # --- Estimated (nested so it can't be confused with observed) ---
        "estimated": {
            "prompt_time_ms": round(prompt_time, 2) if prompt_time is not None else None,
            "review_time_ms": round(review_time, 2),
            "approval_handling_ms": round(approval_handling, 2),
            "correction_ms": round(correction_time, 2),
            "clarification_ms": round(clarification_time, 2),
            "total_human_effort_ms": round(total_estimated, 2),
            # Which constants produced these estimates
            "calibration_version": constants["schema_version"],
        },

        # --- Metadata ---
        "schema_version": constants["schema_version"],
    }

    # Only include trust_note if there was a discrepancy
    if trust_note is not None:
        result["trust_note"] = trust_note

    return result
