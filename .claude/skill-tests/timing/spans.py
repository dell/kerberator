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

from timing._helpers import load_constants, ms_between, parse_iso


# ---------------------------------------------------------------------------
# Internal data structures
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Span:
    """A named time interval [start_ms, end_ms) with a category tag.

    Frozen so spans can't be accidentally mutated after creation.
    Category is either "tool" or "approval_wait" -- used to group spans
    in the per-stage summary.
    """
    name: str        # e.g. "bash", "read", "approval_wait"
    category: str    # "tool" or "approval_wait"
    start_ms: float  # epoch milliseconds
    end_ms: float    # epoch milliseconds

    @property
    def duration_ms(self) -> float:
        """Duration in ms, floored at 0 to guard against floating-point drift."""
        return max(0.0, self.end_ms - self.start_ms)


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


def _epoch_ms(dt) -> float | None:
    """Convert a datetime to epoch milliseconds, or None if input is None."""
    if dt is None:
        return None
    return dt.timestamp() * 1000.0


# ---------------------------------------------------------------------------
# Span extraction -- pair events into timed intervals
# ---------------------------------------------------------------------------

def _tool_call_spans(events: list[Any]) -> list[_Span]:
    """Pair tool_call events with their tool_result to build duration spans.

    Strategy:
    1. First, pair by call_id (the reliable method when adapters provide IDs).
    2. For events without call_id (legacy adapters), fall back to sequential
       pairing: the i-th unpaired tool_call pairs with the i-th unpaired
       tool_result.
    3. Only events where BOTH timestamps are present produce a span.
    """
    # Index tool_call and tool_result events
    calls: dict[str | None, Any] = {}     # call_id -> tool_call event
    call_order: list[Any] = []            # all tool_calls in trace order
    results_by_id: dict[str | None, Any] = {}  # call_id -> tool_result event
    result_order: list[Any] = []          # all tool_results in trace order

    for e in events:
        etype = _get(e, "type")
        if etype == "tool_call":
            cid = _get(e, "call_id")
            if cid is not None and cid not in calls:
                calls[cid] = e
            call_order.append(e)
        elif etype == "tool_result":
            cid = _get(e, "call_id")
            if cid is not None:
                results_by_id[cid] = e
            result_order.append(e)

    spans: list[_Span] = []

    # --- Strategy 1: pair by call_id ---
    paired_call_ids: set[str] = set()
    for cid, call_event in calls.items():
        if cid is not None and cid in results_by_id:
            start = _epoch_ms(parse_iso(_get(call_event, "timestamp")))
            end = _epoch_ms(parse_iso(_get(results_by_id[cid], "timestamp")))
            # Only create span if both timestamps exist and end >= start
            if start is not None and end is not None and end >= start:
                tool_name = _get(call_event, "tool") or "unknown"
                spans.append(_Span(name=tool_name, category="tool", start_ms=start, end_ms=end))
            paired_call_ids.add(cid)

    # --- Strategy 2: sequential fallback for events without call_id ---
    unpaired_calls = [e for e in call_order if _get(e, "call_id") not in paired_call_ids]
    unpaired_results = [e for e in result_order if _get(e, "call_id") not in paired_call_ids]
    # zip stops at the shorter list, so extra calls or results are ignored
    for call_event, result_event in zip(unpaired_calls, unpaired_results):
        start = _epoch_ms(parse_iso(_get(call_event, "timestamp")))
        end = _epoch_ms(parse_iso(_get(result_event, "timestamp")))
        if start is not None and end is not None and end >= start:
            tool_name = _get(call_event, "tool") or "unknown"
            spans.append(_Span(name=tool_name, category="tool", start_ms=start, end_ms=end))

    return spans


def _approval_wait_spans(events: list[Any]) -> list[_Span]:
    """Pair each approval_request with the next approval_decision in sequence.

    Walks events in order. When we see an approval_request, we hold it.
    When the next approval_decision arrives, that's the pair. If the
    decision comes without a prior request, it's ignored.
    """
    spans: list[_Span] = []
    pending_request: Any = None  # the approval_request waiting for a decision

    for e in events:
        etype = _get(e, "type")
        if etype == "approval_request":
            # Hold this request until we find its decision
            pending_request = e
        elif etype == "approval_decision" and pending_request is not None:
            # Pair found -- compute the wait span
            start = _epoch_ms(parse_iso(_get(pending_request, "timestamp")))
            end = _epoch_ms(parse_iso(_get(e, "timestamp")))
            if start is not None and end is not None and end >= start:
                spans.append(_Span(name="approval_wait", category="approval_wait",
                                   start_ms=start, end_ms=end))
            # Reset whether or not we got a valid span
            pending_request = None

    return spans


# ---------------------------------------------------------------------------
# Overlap merging -- prevents double-counting when spans overlap in time
# ---------------------------------------------------------------------------

def _merge_overlapping(spans: list[_Span]) -> float:
    """Compute total duration of non-overlapping merged intervals.

    Algorithm: sort spans by start time, then greedily merge any span
    whose start is <= the previous span's end. This handles overlapping,
    nested, and adjacent spans correctly.

    Example: spans [0-3s, 2-5s] merge to [0-5s] = 5000ms, not 6000ms.
    """
    if not spans:
        return 0.0
    # Convert to (start, end) tuples and sort by start time
    intervals = sorted([(s.start_ms, s.end_ms) for s in spans])
    merged: list[tuple[float, float]] = [intervals[0]]
    for start, end in intervals[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            # Overlapping or adjacent -- extend the previous interval
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            # Gap between intervals -- start a new one
            merged.append((start, end))
    return sum(end - start for start, end in merged)


# ---------------------------------------------------------------------------
# Data quality signals
# ---------------------------------------------------------------------------

def _timestamp_coverage(events: list[Any]) -> float:
    """Fraction of events that have a non-None timestamp (0.0 to 1.0).

    Tells consumers how much of the trace has timing data. A run where
    only 20% of events have timestamps can't produce reliable durations.
    """
    if not events:
        return 0.0
    with_ts = sum(1 for e in events if _get(e, "timestamp") is not None)
    return with_ts / len(events)


# ---------------------------------------------------------------------------
# Per-stage breakdown (optional detail in the output)
# ---------------------------------------------------------------------------

def _per_stage_summary(tool_spans: list[_Span],
                       approval_spans: list[_Span]) -> dict[str, Any] | None:
    """Build a per-category breakdown of spans, or None if there are no spans."""
    if not tool_spans and not approval_spans:
        return None

    result: dict[str, Any] = {}
    if tool_spans:
        # List each tool call with its individual duration
        per_tool: list[dict[str, Any]] = []
        for s in tool_spans:
            per_tool.append({"name": s.name, "ms": round(s.duration_ms, 2)})
        result["tool"] = {
            "count": len(tool_spans),
            "total_ms": round(_merge_overlapping(tool_spans), 2),  # merged, not naive sum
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
    """Extract timing breakdown from an AgentRun and runner stage clocks.

    Parameters
    ----------
    run : AgentRun or dict
        The normalized agent execution record with events and timestamps.
    stage_ms : dict
        Runner's own perf_counter measurements (setup_ms, agent_ms, etc.).
    env : dict
        The normalized evaluation environment (unused by this collector but
        part of the standard interface).

    Returns
    -------
    dict
        Timing metrics to be stored under RunReport.timing["provider_breakdown"].
    """
    constants = load_constants()
    events = _events(run)

    # Sort events by seq (the trusted occurrence order) for consistent processing
    events.sort(key=lambda e: _get(e, "seq", 0))

    # --- Wall clock from AgentRun's start/end timestamps ---
    started = parse_iso(_get(run, "started_at"))
    ended = parse_iso(_get(run, "ended_at"))
    wall_clock = ms_between(started, ended)  # None if either timestamp is missing

    # --- Extract timed spans from events ---
    tool_spans = _tool_call_spans(events)
    approval_spans = _approval_wait_spans(events)

    # --- Compute non-overlapping totals (None if no spans exist) ---
    tool_total = _merge_overlapping(tool_spans) if tool_spans else None
    approval_total = _merge_overlapping(approval_spans) if approval_spans else None

    # --- Model thinking time (estimated by subtraction) ---
    # wall_clock - tool_time - approval_wait = time the LLM spent reasoning
    # This is an estimate because we can't directly measure model inference time
    model_thinking: float | None = None
    if wall_clock is not None:
        subtracted = 0.0
        if tool_total is not None:
            subtracted += tool_total
        if approval_total is not None:
            subtracted += approval_total
        # Floor at 0 -- negative would mean tools+waits exceeded wall clock (rounding)
        model_thinking = max(0.0, wall_clock - subtracted)

    # --- Data quality signals ---
    coverage = _timestamp_coverage(events)
    # Only trust the numbers if we have both run-level timestamps and
    # more than half the events have timestamps
    has_reliable = (started is not None and ended is not None and coverage > 0.5)

    return {
        # Observed from AgentRun timestamps (None if missing)
        "total_wall_clock_ms": round(wall_clock, 2) if wall_clock is not None else None,
        "agent_execution_ms": round(wall_clock, 2) if wall_clock is not None else None,

        # Passthrough from runner's own perf_counter clocks
        "runner_setup_ms": stage_ms.get("setup_ms"),
        "runner_verification_ms": stage_ms.get("verification_ms"),

        # Derived from event timestamp pairs
        "tool_call_total_ms": round(tool_total, 2) if tool_total is not None else None,
        "tool_call_count": len(tool_spans),  # only spans with valid timestamp pairs
        "approval_wait_ms": round(approval_total, 2) if approval_total is not None else None,

        # Estimated (wall clock minus known activity)
        "model_thinking_ms": round(model_thinking, 2) if model_thinking is not None else None,

        # Optional per-category breakdown
        "stages": _per_stage_summary(tool_spans, approval_spans),

        # Metadata for downstream consumers
        "schema_version": constants["schema_version"],
        "timestamp_coverage": round(coverage, 4),
        "has_reliable_timestamps": has_reliable,
    }
