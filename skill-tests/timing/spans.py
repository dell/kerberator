"""Produce standardized execution-time metrics from an AgentRun trace.

The public entry point is collect_timing(run, stage_ms, env) -> dict.
The eval_runner calls this after the agent finishes and places the return
value under report.timing["provider_breakdown"]. It cannot overwrite the
runner's trusted clocks (setup_ms, agent_ms, verification_ms, etc.) --
that protection is enforced by eval_runner.py, not by us.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from timing._helpers import load_constants, ms_between, parse_iso, get, events_list


# ---------------------------------------------------------------------------
# Internal data structures
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Span:
    """A named time interval [start_ms, end_ms) with a category tag."""
    name: str
    category: str    # "tool" or "approval_wait"
    start_ms: float
    end_ms: float

    @property
    def duration_ms(self) -> float:
        return max(0.0, self.end_ms - self.start_ms)


def _epoch_ms(dt) -> float | None:
    if dt is None:
        return None
    return dt.timestamp() * 1000.0


# ---------------------------------------------------------------------------
# Span extraction -- pair events into timed intervals
# ---------------------------------------------------------------------------

def _tool_call_spans(events: list[Any]) -> list[_Span]:
    """Pair tool_call events with their tool_result to build duration spans.

    Strategy:
    1. Pair by call_id (reliable when adapters provide IDs).
    2. For events that BOTH lack a call_id, fall back to sequential pairing.
       Only id-less events enter the fallback; a call with a call_id but no
       matching result is NOT paired with an id-less result.
    """
    calls: dict[str, Any] = {}
    results_by_id: dict[str, Any] = {}
    no_id_calls: list[Any] = []
    no_id_results: list[Any] = []

    for e in events:
        etype = get(e, "type")
        cid = get(e, "call_id")
        if etype == "tool_call":
            if cid is not None:
                if cid not in calls:
                    calls[cid] = e
            else:
                no_id_calls.append(e)
        elif etype == "tool_result":
            if cid is not None:
                if cid not in results_by_id:
                    results_by_id[cid] = e
            else:
                no_id_results.append(e)

    spans: list[_Span] = []

    # --- Strategy 1: pair by call_id ---
    for cid, call_event in calls.items():
        if cid in results_by_id:
            start = _epoch_ms(parse_iso(get(call_event, "timestamp")))
            end = _epoch_ms(parse_iso(get(results_by_id[cid], "timestamp")))
            if start is not None and end is not None and end >= start:
                tool_name = get(call_event, "tool") or "unknown"
                spans.append(_Span(name=tool_name, category="tool", start_ms=start, end_ms=end))

    # --- Strategy 2: sequential fallback for events that both lack call_id ---
    for call_event, result_event in zip(no_id_calls, no_id_results):
        start = _epoch_ms(parse_iso(get(call_event, "timestamp")))
        end = _epoch_ms(parse_iso(get(result_event, "timestamp")))
        if start is not None and end is not None and end >= start:
            tool_name = get(call_event, "tool") or "unknown"
            spans.append(_Span(name=tool_name, category="tool", start_ms=start, end_ms=end))

    return spans


def _approval_wait_spans(events: list[Any]) -> list[_Span]:
    """Pair each approval_request with its approval_decision by event_id.

    The ApprovalController stamps each decision with the request's event_id,
    so we pair by matching event_id rather than sequential order. This handles
    cases where multiple requests arrive before any decision (R1, R2, D1, D2).
    """
    requests: dict[str, Any] = {}
    spans: list[_Span] = []

    for e in events:
        etype = get(e, "type")
        if etype == "approval_request":
            eid = get(e, "event_id")
            if eid is not None:
                requests[eid] = e
        elif etype == "approval_decision":
            eid = get(e, "event_id")
            if eid is not None and eid in requests:
                req = requests[eid]
                start = _epoch_ms(parse_iso(get(req, "timestamp")))
                end = _epoch_ms(parse_iso(get(e, "timestamp")))
                if start is not None and end is not None and end >= start:
                    spans.append(_Span(name="approval_wait", category="approval_wait",
                                       start_ms=start, end_ms=end))

    return spans


# ---------------------------------------------------------------------------
# Overlap merging -- prevents double-counting when spans overlap in time
# ---------------------------------------------------------------------------

def _merge_overlapping(spans: list[_Span]) -> float:
    """Compute total duration of non-overlapping merged intervals."""
    if not spans:
        return 0.0
    intervals = sorted([(s.start_ms, s.end_ms) for s in spans])
    merged: list[tuple[float, float]] = [intervals[0]]
    for start, end in intervals[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return sum(end - start for start, end in merged)


# ---------------------------------------------------------------------------
# Data quality signals
# ---------------------------------------------------------------------------

def _timestamp_coverage(events: list[Any]) -> float:
    """Fraction of events that have a parseable timestamp (0.0 to 1.0).

    Uses parse_iso to validate, not just check for non-None. A timestamp
    string that can't be parsed counts as missing.
    """
    if not events:
        return 0.0
    valid = sum(1 for e in events if parse_iso(get(e, "timestamp")) is not None)
    return valid / len(events)


# ---------------------------------------------------------------------------
# Per-stage breakdown
# ---------------------------------------------------------------------------

def _per_stage_summary(tool_spans: list[_Span],
                       approval_spans: list[_Span]) -> dict[str, Any] | None:
    if not tool_spans and not approval_spans:
        return None

    result: dict[str, Any] = {}
    if tool_spans:
        per_tool: list[dict[str, Any]] = []
        for s in tool_spans:
            per_tool.append({"name": s.name, "ms": round(s.duration_ms, 2)})
        result["tool"] = {
            "count": len(tool_spans),
            "total_ms": round(_merge_overlapping(tool_spans), 2),
            "spans": per_tool,
        }
    if approval_spans:
        result["approval_wait"] = {
            "count": len(approval_spans),
            "total_ms": round(_merge_overlapping(approval_spans), 2),
        }
    return result


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def collect_timing(run: Any, stage_ms: dict[str, float],
                   env: dict[str, Any]) -> dict[str, Any]:
    constants = load_constants()
    events = events_list(run)
    events.sort(key=lambda e: get(e, "seq", 0))

    started = parse_iso(get(run, "started_at"))
    ended = parse_iso(get(run, "ended_at"))
    wall_clock = ms_between(started, ended)

    tool_spans = _tool_call_spans(events)
    approval_spans = _approval_wait_spans(events)

    tool_total = _merge_overlapping(tool_spans) if tool_spans else None
    approval_total = _merge_overlapping(approval_spans) if approval_spans else None

    # Merge ALL spans (tool + approval) together before subtracting from
    # wall clock, so overlapping tool/approval intervals aren't double-counted.
    model_thinking: float | None = None
    if wall_clock is not None:
        all_spans = tool_spans + approval_spans
        merged_total = _merge_overlapping(all_spans) if all_spans else 0.0
        model_thinking = max(0.0, wall_clock - merged_total)

    coverage = _timestamp_coverage(events)
    has_reliable = (started is not None and ended is not None and coverage > 0.5)

    return {
        "total_wall_clock_ms": round(wall_clock, 2) if wall_clock is not None else None,
        "agent_execution_ms": round(wall_clock, 2) if wall_clock is not None else None,
        "runner_setup_ms": stage_ms.get("setup_ms"),
        "runner_verification_ms": stage_ms.get("verification_ms"),
        "tool_call_total_ms": round(tool_total, 2) if tool_total is not None else None,
        "tool_call_count": len(tool_spans),
        "approval_wait_ms": round(approval_total, 2) if approval_total is not None else None,
        "model_thinking_ms": round(model_thinking, 2) if model_thinking is not None else None,
        "stages": _per_stage_summary(tool_spans, approval_spans),
        "schema_version": constants["schema_version"],
        "timestamp_coverage": round(coverage, 4),
        "has_reliable_timestamps": has_reliable,
    }
