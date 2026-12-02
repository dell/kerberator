"""Measure human involvement in an agent evaluation run.

The public entry point is summarize_human_effort(run, observed_counts) -> dict.
The eval_runner calls this after the agent finishes and places the return
value under report.human_effort["collector_metrics"]. It cannot overwrite the
runner's trusted observed counts (approval_requests, approval_decisions).

The output separates observed counts (from the trace) from estimated values
(computed using calibration constants). Estimated values are nested under
an "estimated" key so it's structurally impossible to confuse the two.

Real trace structure (from ApprovalController.apply_to_run):
- Adapters NEVER emit user_message or approval_decision events
- The runner inserts approval_decision events paired by event_id
- The initial prompt is NOT an event; it comes from the ExecutionRequest
- Replies/clarifications appear as approval_decision events with text
- Corrections appear as deny decisions with text in the resumed phase
"""
from __future__ import annotations

from typing import Any

from timing._helpers import load_constants, ms_between, parse_iso, get, events_list


# ---------------------------------------------------------------------------
# Event counters -- each counts a specific type of human-relevant event
# ---------------------------------------------------------------------------

def _count_approval_requests(events: list[Any]) -> int:
    """Count how many times the agent asked for approval to run a command."""
    return sum(1 for e in events if get(e, "type") == "approval_request")


def _count_human_decisions(events: list[Any]) -> int:
    """Count approval_decision events where the human actively decided.

    Only approve, deny, and reply count -- these require human attention.
    Withhold is excluded because the harness silently drops the request
    without bothering the human (zero human cost).
    """
    count = 0
    for e in events:
        if get(e, "type") != "approval_decision":
            continue
        decision = get(e, "decision")
        if decision in ("approve", "deny", "reply"):
            count += 1
    return count


def _count_clarifications(events: list[Any]) -> int:
    """Count reply decisions -- these represent the human answering a question.

    In a real eval run, there are no user_message events. Instead,
    clarifications come as approval_decision events with decision="reply"
    and text containing the human's answer.
    """
    return sum(1 for e in events
               if get(e, "type") == "approval_decision"
               and get(e, "decision") == "reply")


def _count_corrections(events: list[Any]) -> int:
    """Count deny decisions -- these represent the human rejecting and correcting.

    A deny decision means the human read the proposed action, decided it was
    wrong, and typed a correction. This is more expensive than a simple
    approval because the human had to diagnose the problem.
    """
    return sum(1 for e in events
               if get(e, "type") == "approval_decision"
               and get(e, "decision") == "deny")


# ---------------------------------------------------------------------------
# Observed timing from approval events
# ---------------------------------------------------------------------------

def _measure_approval_wait_ms(events: list[Any]) -> float | None:
    """Sum of observed time between approval_request and approval_decision pairs.

    Pairs by event_id (matching how ApprovalController stamps decisions).
    Returns None (not 0) if no pairs had valid timestamps -- per the
    missing_value_convention in constants.json.

    Note: approval_decision timestamps are stamped by apply_to_run AFTER the
    agent finishes, not when the decision was actually made. This means the
    measured wait includes post-agent processing time. For accurate wait
    times, use controller.wait_ms from the runner's observed_counts instead.
    """
    total: float = 0.0
    found_any = False
    requests: dict[str, Any] = {}

    for e in events:
        etype = get(e, "type")
        if etype == "approval_request":
            eid = get(e, "event_id")
            if eid is not None:
                requests[eid] = e
        elif etype == "approval_decision":
            eid = get(e, "event_id")
            if eid is not None and eid in requests:
                start = parse_iso(get(requests[eid], "timestamp"))
                end = parse_iso(get(e, "timestamp"))
                gap = ms_between(start, end)
                if gap is not None:
                    total += gap
                    found_any = True

    return total if found_any else None


# ---------------------------------------------------------------------------
# Estimation helpers -- uses calibration constants from constants.json
# ---------------------------------------------------------------------------

def _estimate_prompt_time_ms(run: Any, events: list[Any], constants: dict) -> float | None:
    """Estimate how long it took the human to type the initial prompt.

    The initial prompt is NOT a trace event in real runs. We look for it in
    the ExecutionRequest's prompt field (passed through the run). Falls back
    to the first user_message event for test compatibility.
    Returns None if no prompt text can be found.
    """
    words_per_ms = constants.get("calibration_constants", {}).get("prompt_words_per_ms", 0.000833)
    if words_per_ms <= 0:
        return None

    # Try the run-level prompt field first (from ExecutionRequest)
    prompt = get(run, "prompt")
    if prompt:
        text = str(prompt).strip()
        if text:
            return len(text.split()) / words_per_ms

    # Fallback: first user_message event (for test compatibility)
    for e in events:
        if get(e, "type") == "user_message" and get(e, "source") == "harness":
            text = (get(e, "text") or "").strip()
            if not text:
                continue
            return len(text.split()) / words_per_ms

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
        Note: approval_decisions includes withhold, so we don't use it to
        override human_decision_count (which excludes withhold).

    Returns
    -------
    dict
        Human-effort metrics stored under RunReport.human_effort["collector_metrics"].
        Observed counts are from the trace. Estimated values use calibration
        constants and are nested under the "estimated" key.
    """
    constants = load_constants()
    cal = constants.get("calibration_constants", {})
    events = events_list(run)
    events.sort(key=lambda e: get(e, "seq", 0))

    # -----------------------------------------------------------------------
    # Observed counts -- derived directly from trace events
    # -----------------------------------------------------------------------
    approval_requests = _count_approval_requests(events)
    human_decisions = _count_human_decisions(events)
    clarifications = _count_clarifications(events)
    corrections = _count_corrections(events)
    observed_wait = _measure_approval_wait_ms(events)

    # Use controller.wait_ms if available (more accurate than trace timestamps)
    runner_wait = observed_counts.get("wait_ms")
    if runner_wait is not None:
        observed_wait = float(runner_wait)

    # -----------------------------------------------------------------------
    # Cross-check with runner's trusted counts
    # Only use runner's approval_requests count (not approval_decisions,
    # which includes withhold and would inflate human_decision_count).
    # -----------------------------------------------------------------------
    runner_requests = observed_counts.get("approval_requests")
    trust_note: str | None = None

    if runner_requests is not None and runner_requests != approval_requests:
        trust_note = (f"Trace counted {approval_requests} approval_requests but "
                      f"runner observed {runner_requests}; using runner count")
        approval_requests = runner_requests

    # -----------------------------------------------------------------------
    # Estimated values -- computed from counts * calibration constants
    # T_human = t_prompt + sum(active_decisions)*t_approve
    #           + sum(clarifications)*t_answer + sum(corrections)*t_correct
    #           + t_review
    # Only active decisions (approve/deny/reply) are charged, not withhold.
    # -----------------------------------------------------------------------
    prompt_time = _estimate_prompt_time_ms(run, events, constants)

    review_time = float(cal.get("review_ms", 10000))

    # Charge approval handling only for active human decisions, not withhold
    approval_handling = float(human_decisions) * float(cal.get("approval_decision_ms", 15000))

    # Corrections: each deny decision costs ~45s
    correction_time = float(corrections) * float(cal.get("correction_ms", 45000))

    # Clarifications: each reply decision costs ~30s
    clarification_time = float(clarifications) * float(cal.get("clarification_answer_ms", 30000))

    components = [review_time, approval_handling, correction_time, clarification_time]
    if prompt_time is not None:
        components.append(prompt_time)
    total_estimated = sum(components)

    # -----------------------------------------------------------------------
    # Build the result dict
    # -----------------------------------------------------------------------
    result: dict[str, Any] = {
        "approval_request_count": approval_requests,
        "human_decision_count": human_decisions,
        "clarification_count": clarifications,
        "correction_count": corrections,
        "observed_approval_wait_ms": round(observed_wait, 2) if observed_wait is not None else None,

        "estimated": {
            "prompt_time_ms": round(prompt_time, 2) if prompt_time is not None else None,
            "review_time_ms": round(review_time, 2),
            "approval_handling_ms": round(approval_handling, 2),
            "correction_ms": round(correction_time, 2),
            "clarification_ms": round(clarification_time, 2),
            "total_human_effort_ms": round(total_estimated, 2),
            "calibration_version": constants["schema_version"],
        },

        "schema_version": constants["schema_version"],
    }

    if trust_note is not None:
        result["trust_note"] = trust_note

    return result
