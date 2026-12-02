#!/usr/bin/env python3
"""Tests for timing/spans.py and timing/human_effort.py.

Covers: constants.json integrity, time calculations, overlapping spans,
missing timestamps, counts, estimated vs observed metrics, and invalid input.

Run from repo root:
  python3 -m pytest .claude/skill-tests/tests/test_timing.py -v
  python3 -m unittest discover -s .claude/skill-tests/tests -p 'test_timing.py' -v
"""
from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path

# Add skill-tests to path so timing package is importable.
# This mirrors how grade.py files in each suite add their parent to sys.path.
_SKILL_TESTS = Path(__file__).resolve().parents[1]
if str(_SKILL_TESTS) not in sys.path:
    sys.path.insert(0, str(_SKILL_TESTS))

from timing._helpers import load_constants, ms_between, parse_iso
from timing.spans import collect_timing
from timing.human_effort import summarize_human_effort

# ---------------------------------------------------------------------------
# Test helpers -- factories for building AgentRun-shaped dicts
# ---------------------------------------------------------------------------

# Base timestamp used throughout all tests (arbitrary fixed point in time)
_T0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    """Convert a datetime to an ISO 8601 string (the format AgentRun uses)."""
    return dt.isoformat()


def _event(seq: int, etype: str, timestamp: datetime | None = None, **kwargs) -> dict:
    """Build a minimal event dict matching the AgentEvent shape.

    Every event needs a seq (occurrence order) and type. Timestamp is optional
    because some tests deliberately omit it to exercise missing-data paths.
    Extra kwargs become additional fields (tool, call_id, decision, etc.).
    """
    e: dict = {"seq": seq, "type": etype}
    if timestamp is not None:
        e["timestamp"] = _iso(timestamp)
    # Spread any additional fields (tool name, call_id, source, etc.)
    for k, v in kwargs.items():
        e[k] = v
    return e


def _make_run(started_at: datetime | None = None,
              ended_at: datetime | None = None,
              events: list[dict] | None = None,
              **extra) -> dict:
    """Build a minimal AgentRun-shaped dict for testing.

    Uses plain dicts rather than actual AgentRun dataclasses because the
    shared harness types are on a feature branch, not main. The timing
    module's duck-typing via _get() handles both formats identically.
    """
    run: dict = {
        "provider": "mock",
        "arm": "skill",
        "status": "completed",
        "events": events or [],
    }
    # Only set timestamps if provided -- tests for missing timestamps pass None
    if started_at is not None:
        run["started_at"] = _iso(started_at)
    if ended_at is not None:
        run["ended_at"] = _iso(ended_at)
    # Allow tests to inject extra fields (e.g., custom provider metadata)
    run.update(extra)
    return run


# ---------------------------------------------------------------------------
# Group 1: constants.json integrity
# Tests that the shared data dictionary is well-formed and complete.
# If constants.json is malformed, every collector will fail at import time.
# ---------------------------------------------------------------------------

class TestConstantsJson(unittest.TestCase):
    def setUp(self):
        # Load once per test class via the cached loader
        self.constants = load_constants()

    def test_constants_is_valid_json(self):
        """Verify constants.json parses as valid JSON (not just importable)."""
        path = Path(__file__).resolve().parents[1] / "timing" / "constants.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertIsInstance(data, dict)

    def test_constants_has_schema_version(self):
        """schema_version ties outputs to the constants that produced them."""
        self.assertIn("schema_version", self.constants)
        self.assertIsInstance(self.constants["schema_version"], str)

    def test_constants_time_unit_is_ms(self):
        """All timing values use milliseconds -- verify the declared unit."""
        self.assertEqual(self.constants["time_unit"], "ms")

    def test_calibration_constants_are_positive(self):
        """Every numeric calibration constant must be > 0 (zero means 'free')."""
        cal = self.constants["calibration_constants"]
        for key, value in cal.items():
            # Skip documentation strings (e.g., "approval_decision_ms_note")
            if key.endswith("_note"):
                continue
            self.assertIsInstance(value, (int, float), f"{key} is not numeric")
            self.assertGreater(value, 0, f"{key} must be positive")

    def test_missing_value_convention_mentions_null(self):
        """Convention doc must reference null/None (our sentinel for 'unknown')."""
        convention = self.constants["missing_value_convention"]
        self.assertIn("null", convention.lower())

    def test_load_constants_returns_independent_copies(self):
        """Mutating the returned dict must not corrupt the cache."""
        first = load_constants()
        first["INJECTED_KEY"] = "corrupt"
        second = load_constants()
        self.assertNotIn("INJECTED_KEY", second)


# ---------------------------------------------------------------------------
# Group 2: _helpers (parse_iso, ms_between)
# These are the foundation -- if parsing or subtraction is wrong, every
# duration computed by spans.py and human_effort.py will be wrong too.
# ---------------------------------------------------------------------------

class TestHelpers(unittest.TestCase):
    def test_parse_iso_valid(self):
        """Standard ISO 8601 with timezone parses to the correct datetime."""
        dt = parse_iso("2026-11-29T12:00:00+00:00")
        self.assertEqual(dt, _T0)

    def test_parse_iso_none(self):
        """None input (missing timestamp) returns None, never raises."""
        self.assertIsNone(parse_iso(None))

    def test_parse_iso_invalid(self):
        """Garbage string returns None -- the caller handles it as missing."""
        self.assertIsNone(parse_iso("not-a-date"))

    def test_parse_iso_naive_gets_utc(self):
        """Timestamps without timezone info are assumed UTC per our convention."""
        dt = parse_iso("2026-11-29T12:00:00")
        self.assertIsNotNone(dt)
        self.assertEqual(dt.tzinfo, timezone.utc)

    def test_ms_between_normal(self):
        """5 seconds between two datetimes = 5000.0 milliseconds."""
        start = _T0
        end = _T0 + timedelta(seconds=5)
        self.assertAlmostEqual(ms_between(start, end), 5000.0)

    def test_ms_between_none_start(self):
        """Missing start time -> None (can't compute duration)."""
        self.assertIsNone(ms_between(None, _T0))

    def test_ms_between_none_end(self):
        """Missing end time -> None (can't compute duration)."""
        self.assertIsNone(ms_between(_T0, None))

    def test_ms_between_negative(self):
        """Negative duration (clock skew) returns None, not a negative number."""
        end = _T0 - timedelta(seconds=1)
        self.assertIsNone(ms_between(_T0, end))


# ---------------------------------------------------------------------------
# Group 3: collect_timing -- basic behavior
# Verifies the happy path: complete timestamps, tool pairing, passthrough.
# ---------------------------------------------------------------------------

class TestCollectTimingBasic(unittest.TestCase):
    def test_returns_dict(self):
        """Bare minimum: even an empty run returns a dict (never raises)."""
        run = _make_run()
        result = collect_timing(run, {}, {})
        self.assertIsInstance(result, dict)

    def test_schema_version_matches_constants(self):
        """Output schema_version must match constants.json so consumers can
        verify which metric definitions produced a given report."""
        run = _make_run()
        result = collect_timing(run, {}, {})
        constants = load_constants()
        self.assertEqual(result["schema_version"], constants["schema_version"])

    def test_wall_clock_from_timestamps(self):
        """Wall clock = ended_at - started_at, in milliseconds."""
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=10))
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["total_wall_clock_ms"], 10000.0)
        # agent_execution_ms mirrors wall clock (same value, different semantic)
        self.assertAlmostEqual(result["agent_execution_ms"], 10000.0)

    def test_tool_call_duration_from_paired_events(self):
        """A tool_call at t=1s paired with tool_result at t=4s = 3000ms."""
        t1 = _T0 + timedelta(seconds=1)
        t2 = _T0 + timedelta(seconds=4)
        events = [
            _event(0, "tool_call", timestamp=t1, tool="bash", call_id="c1"),
            _event(1, "tool_result", timestamp=t2, call_id="c1"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=5), events=events)
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["tool_call_total_ms"], 3000.0)
        self.assertEqual(result["tool_call_count"], 1)

    def test_runner_stage_passthrough(self):
        """Runner's own perf_counter clocks are passed through unchanged."""
        run = _make_run()
        stage = {"setup_ms": 500.0, "verification_ms": 300.0}
        result = collect_timing(run, stage, {})
        self.assertEqual(result["runner_setup_ms"], 500.0)
        self.assertEqual(result["runner_verification_ms"], 300.0)

    def test_complete_timestamps_all_keys_present(self):
        """When a run has full timestamps and events, all output keys exist."""
        t1 = _T0 + timedelta(seconds=1)
        t2 = _T0 + timedelta(seconds=3)
        events = [
            _event(0, "agent_message", timestamp=_T0, text="hello"),
            _event(1, "tool_call", timestamp=t1, tool="bash", call_id="c1"),
            _event(2, "tool_result", timestamp=t2, call_id="c1"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=5), events=events)
        result = collect_timing(run, {}, {})
        # Exhaustive key check -- if we add a key to the output, add it here too
        expected_keys = {
            "total_wall_clock_ms", "agent_execution_ms", "runner_setup_ms",
            "runner_verification_ms", "tool_call_total_ms", "tool_call_count",
            "approval_wait_ms", "model_thinking_ms", "stages", "schema_version",
            "timestamp_coverage", "has_reliable_timestamps",
        }
        self.assertEqual(set(result.keys()), expected_keys)


# ---------------------------------------------------------------------------
# Group 4: collect_timing -- edge cases
# Exercises degraded inputs: missing timestamps, empty events, sparse data.
# Every None in the output represents "couldn't measure" per our convention.
# ---------------------------------------------------------------------------

class TestCollectTimingEdgeCases(unittest.TestCase):
    def test_missing_started_at_gives_none_wall_clock(self):
        """No start time means we can't compute wall clock -> None."""
        run = _make_run(ended_at=_T0 + timedelta(seconds=5))
        result = collect_timing(run, {}, {})
        self.assertIsNone(result["total_wall_clock_ms"])

    def test_missing_ended_at_gives_none_wall_clock(self):
        """No end time means we can't compute wall clock -> None."""
        run = _make_run(started_at=_T0)
        result = collect_timing(run, {}, {})
        self.assertIsNone(result["total_wall_clock_ms"])

    def test_no_events_gives_zero_tool_count(self):
        """A run with no events has zero tool calls (not None -- genuinely zero)."""
        run = _make_run()
        result = collect_timing(run, {}, {})
        self.assertEqual(result["tool_call_count"], 0)

    def test_events_without_timestamps_give_none_durations(self):
        """Tool events that lack timestamps can't produce spans -> None total,
        and they don't count toward tool_call_count (no valid pair)."""
        events = [
            _event(0, "tool_call", tool="bash", call_id="c1"),
            _event(1, "tool_result", call_id="c1"),
        ]
        run = _make_run(events=events)
        result = collect_timing(run, {}, {})
        self.assertIsNone(result["tool_call_total_ms"])
        self.assertEqual(result["tool_call_count"], 0)

    def test_timestamp_coverage_zero_when_none(self):
        """Events with no timestamps -> 0% coverage."""
        events = [
            _event(0, "tool_call", tool="bash"),
            _event(1, "tool_result"),
        ]
        run = _make_run(events=events)
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["timestamp_coverage"], 0.0)

    def test_timestamp_coverage_one_when_all_present(self):
        """Events where every one has a timestamp -> 100% coverage."""
        events = [
            _event(0, "agent_message", timestamp=_T0, text="hi"),
            _event(1, "tool_call", timestamp=_T0 + timedelta(seconds=1), tool="bash"),
        ]
        run = _make_run(events=events)
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["timestamp_coverage"], 1.0)

    def test_has_reliable_timestamps_false_when_sparse(self):
        """Run has started_at/ended_at but 0% event coverage -> unreliable.
        The threshold is >50% coverage AND both run-level timestamps present."""
        events = [
            _event(0, "tool_call", tool="bash"),
            _event(1, "tool_result"),
            _event(2, "agent_message", text="done"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=5), events=events)
        result = collect_timing(run, {}, {})
        self.assertFalse(result["has_reliable_timestamps"])

    def test_has_reliable_timestamps_true_when_good(self):
        """Run with both endpoints and 100% event coverage -> reliable."""
        events = [
            _event(0, "agent_message", timestamp=_T0, text="hi"),
            _event(1, "tool_call", timestamp=_T0 + timedelta(seconds=1), tool="bash", call_id="c1"),
            _event(2, "tool_result", timestamp=_T0 + timedelta(seconds=2), call_id="c1"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=5), events=events)
        result = collect_timing(run, {}, {})
        self.assertTrue(result["has_reliable_timestamps"])

    def test_empty_run_does_not_crash(self):
        """Completely empty dict (no fields at all) must not raise."""
        result = collect_timing({}, {}, {})
        self.assertIsInstance(result, dict)
        self.assertIsNone(result["total_wall_clock_ms"])


# ---------------------------------------------------------------------------
# Group 5: collect_timing -- overlapping spans
# The merge algorithm (sort by start, greedy extend) must handle overlapping,
# adjacent, and nested tool-call intervals without double-counting.
# ---------------------------------------------------------------------------

class TestOverlappingSpans(unittest.TestCase):
    def test_overlapping_tool_spans_not_double_counted(self):
        """Tool A: 0-3s, Tool B: 2-5s -> merged = 0-5s = 5000ms (not 6000).
        Without merging, naive sum would be 3000+3000=6000ms."""
        events = [
            _event(0, "tool_call", timestamp=_T0, tool="a", call_id="c1"),
            _event(1, "tool_call", timestamp=_T0 + timedelta(seconds=2), tool="b", call_id="c2"),
            _event(2, "tool_result", timestamp=_T0 + timedelta(seconds=3), call_id="c1"),
            _event(3, "tool_result", timestamp=_T0 + timedelta(seconds=5), call_id="c2"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=6), events=events)
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["tool_call_total_ms"], 5000.0)
        # Both spans still count individually even though they overlap
        self.assertEqual(result["tool_call_count"], 2)

    def test_adjacent_spans_sum_correctly(self):
        """Tool A: 0-2s, Tool B: 2-4s -> total = 4000ms.
        Adjacent (touching) spans merge into one continuous interval."""
        events = [
            _event(0, "tool_call", timestamp=_T0, tool="a", call_id="c1"),
            _event(1, "tool_result", timestamp=_T0 + timedelta(seconds=2), call_id="c1"),
            _event(2, "tool_call", timestamp=_T0 + timedelta(seconds=2), tool="b", call_id="c2"),
            _event(3, "tool_result", timestamp=_T0 + timedelta(seconds=4), call_id="c2"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=5), events=events)
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["tool_call_total_ms"], 4000.0)

    def test_nested_spans_use_outer_duration(self):
        """Tool A: 0-5s contains Tool B: 1-3s -> merged = 0-5s = 5000ms.
        The inner span is fully contained, so only the outer matters."""
        events = [
            _event(0, "tool_call", timestamp=_T0, tool="a", call_id="c1"),
            _event(1, "tool_call", timestamp=_T0 + timedelta(seconds=1), tool="b", call_id="c2"),
            _event(2, "tool_result", timestamp=_T0 + timedelta(seconds=3), call_id="c2"),
            _event(3, "tool_result", timestamp=_T0 + timedelta(seconds=5), call_id="c1"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=6), events=events)
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["tool_call_total_ms"], 5000.0)


# ---------------------------------------------------------------------------
# Group 6: collect_timing -- approval wait
# Approval waits are human-blocking pauses where the agent asked permission
# and had to wait for the human to approve/deny.
# ---------------------------------------------------------------------------

class TestApprovalWait(unittest.TestCase):
    def test_approval_wait_measured(self):
        """15 seconds between request and decision = 15000ms wait."""
        events = [
            _event(0, "approval_request", timestamp=_T0, text="run rotation?"),
            _event(1, "approval_decision", timestamp=_T0 + timedelta(seconds=15),
                   decision="approve", source="harness"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=20), events=events)
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["approval_wait_ms"], 15000.0)

    def test_approval_wait_none_when_no_events(self):
        """No approval events -> None (not 0, because 0 means 'measured zero')."""
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=5))
        result = collect_timing(run, {}, {})
        self.assertIsNone(result["approval_wait_ms"])

    def test_approval_wait_none_when_timestamps_missing(self):
        """Approval events exist but lack timestamps -> can't measure -> None."""
        events = [
            _event(0, "approval_request", text="run?"),
            _event(1, "approval_decision", decision="approve", source="harness"),
        ]
        run = _make_run(events=events)
        result = collect_timing(run, {}, {})
        self.assertIsNone(result["approval_wait_ms"])

    def test_multiple_approval_waits_summed(self):
        """Two approval cycles: 10s + 5s = 15000ms total wait.
        Each request-decision pair is measured independently then summed."""
        events = [
            _event(0, "approval_request", timestamp=_T0),
            _event(1, "approval_decision", timestamp=_T0 + timedelta(seconds=10),
                   decision="deny", source="harness"),
            _event(2, "approval_request", timestamp=_T0 + timedelta(seconds=15)),
            _event(3, "approval_decision", timestamp=_T0 + timedelta(seconds=20),
                   decision="approve", source="harness"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=25), events=events)
        result = collect_timing(run, {}, {})
        # 10s (first pair) + 5s (second pair) = 15s total
        self.assertAlmostEqual(result["approval_wait_ms"], 15000.0)


# ---------------------------------------------------------------------------
# Group 7: collect_timing -- model thinking (estimated by subtraction)
# model_thinking_ms = wall_clock - tool_time - approval_wait
# This is the residual time the LLM spent reasoning between tool calls.
# ---------------------------------------------------------------------------

class TestModelThinking(unittest.TestCase):
    def test_model_thinking_computed(self):
        """10s wall clock - 3s tools - 0s approval = 7s model thinking."""
        events = [
            _event(0, "tool_call", timestamp=_T0 + timedelta(seconds=1), tool="bash", call_id="c1"),
            _event(1, "tool_result", timestamp=_T0 + timedelta(seconds=4), call_id="c1"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=10), events=events)
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["model_thinking_ms"], 7000.0)

    def test_model_thinking_none_without_wall_clock(self):
        """Without wall clock, we can't subtract anything -> None."""
        run = _make_run()
        result = collect_timing(run, {}, {})
        self.assertIsNone(result["model_thinking_ms"])


# ---------------------------------------------------------------------------
# Group 8: summarize_human_effort -- counts
# These tests verify that event-type counting works correctly:
# - approval_request events are counted
# - withhold decisions are excluded (zero human cost)
# - only source="harness" user_messages count (trusted origin)
# - phase="resumed" user_messages are the corrective-action subset
# ---------------------------------------------------------------------------

class TestHumanEffortCounts(unittest.TestCase):
    def test_approval_request_count(self):
        """Two approval_request events -> count = 2."""
        events = [
            _event(0, "approval_request", text="run rotation?"),
            _event(1, "approval_decision", decision="approve", source="harness"),
            _event(2, "approval_request", text="restart?"),
            _event(3, "approval_decision", decision="deny", source="harness"),
        ]
        run = _make_run(events=events)
        result = summarize_human_effort(run, {})
        self.assertEqual(result["approval_request_count"], 2)

    def test_human_decision_count_excludes_withhold(self):
        """Withhold = harness silently drops the request (no human cost).
        Only approve/deny/reply require human attention and count."""
        events = [
            _event(0, "approval_request"),
            _event(1, "approval_decision", decision="withhold", source="harness"),
            _event(2, "approval_request"),
            _event(3, "approval_decision", decision="approve", source="harness"),
        ]
        run = _make_run(events=events)
        result = summarize_human_effort(run, {})
        # Only the "approve" counts, not the "withhold"
        self.assertEqual(result["human_decision_count"], 1)

    def test_manual_interventions_counted(self):
        """user_message events with source=harness are trusted human messages.
        Both initial and resumed phases count as interventions."""
        events = [
            _event(0, "user_message", text="try again", source="harness", phase="initial"),
            _event(1, "user_message", text="wrong ns", source="harness", phase="resumed"),
        ]
        run = _make_run(events=events)
        result = summarize_human_effort(run, {})
        self.assertEqual(result["manual_intervention_count"], 2)

    def test_corrective_actions_from_resumed_phase(self):
        """Corrective actions are the subset of interventions in phase=resumed.
        These happen after the agent hit a problem and had to be corrected."""
        events = [
            _event(0, "user_message", text="go", source="harness", phase="initial"),
            _event(1, "user_message", text="wrong ns", source="harness", phase="resumed"),
            _event(2, "user_message", text="fix it", source="harness", phase="resumed"),
        ]
        run = _make_run(events=events)
        result = summarize_human_effort(run, {})
        # 2 resumed-phase messages = 2 corrective actions
        self.assertEqual(result["manual_corrective_action_count"], 2)
        # All 3 source=harness messages count as interventions
        self.assertEqual(result["manual_intervention_count"], 3)

    def test_zero_counts_on_empty_events(self):
        """No events at all -> every count is zero (not None -- genuinely zero)."""
        run = _make_run()
        result = summarize_human_effort(run, {})
        self.assertEqual(result["approval_request_count"], 0)
        self.assertEqual(result["human_decision_count"], 0)
        self.assertEqual(result["manual_intervention_count"], 0)
        self.assertEqual(result["manual_corrective_action_count"], 0)

    def test_runner_observed_counts_preferred(self):
        """When the runner's ApprovalController count disagrees with our trace
        count, we trust the runner (it's the authoritative source) and add a
        trust_note explaining the discrepancy."""
        events = [
            _event(0, "approval_request"),
        ]
        run = _make_run(events=events)
        # Runner says 3 requests, trace shows 1 -> use runner's 3
        result = summarize_human_effort(run, {"approval_requests": 3})
        self.assertEqual(result["approval_request_count"], 3)
        self.assertIn("trust_note", result)


# ---------------------------------------------------------------------------
# Group 9: summarize_human_effort -- estimated values
# Estimated values use calibration constants from constants.json and are
# nested under the "estimated" key so they can't be confused with observed.
# ---------------------------------------------------------------------------

class TestHumanEffortEstimated(unittest.TestCase):
    def test_estimated_nested_under_key(self):
        """Structural check: estimated values live under result["estimated"]."""
        run = _make_run()
        result = summarize_human_effort(run, {})
        self.assertIn("estimated", result)
        self.assertIsInstance(result["estimated"], dict)

    def test_estimated_total_is_sum_of_components(self):
        """T_human = prompt + review + approvals + corrections + clarifications.
        total_human_effort_ms must equal the sum of its parts."""
        events = [
            _event(0, "user_message", text="diagnose tenant demo", source="harness", phase="initial"),
            _event(1, "approval_request"),
            _event(2, "approval_decision", decision="approve", source="harness"),
        ]
        run = _make_run(events=events)
        result = summarize_human_effort(run, {})
        est = result["estimated"]
        # Reconstruct the total from individual components
        components = [
            est["review_time_ms"],
            est["approval_handling_ms"],
            est["correction_ms"],
            est["clarification_ms"],
        ]
        if est["prompt_time_ms"] is not None:
            components.append(est["prompt_time_ms"])
        self.assertAlmostEqual(est["total_human_effort_ms"], sum(components))

    def test_calibration_version_in_output(self):
        """Consumers need to know which constants produced these estimates.
        calibration_version must match the current schema_version."""
        run = _make_run()
        result = summarize_human_effort(run, {})
        constants = load_constants()
        self.assertEqual(result["estimated"]["calibration_version"],
                         constants["schema_version"])

    def test_prompt_time_from_word_count(self):
        """4 words / 0.05 words_per_ms = 80ms estimated typing time.
        words_per_ms=0.05 means 50 words per minute (a reasonable typing speed)."""
        events = [
            _event(0, "user_message", text="is tenant demo healthy", source="harness"),
        ]
        run = _make_run(events=events)
        result = summarize_human_effort(run, {})
        self.assertAlmostEqual(result["estimated"]["prompt_time_ms"], 80.0)

    def test_whitespace_only_prompt_gives_none(self):
        """Whitespace-only prompt text has no real words -> None, not 0.0."""
        events = [
            _event(0, "user_message", text="   ", source="harness"),
        ]
        run = _make_run(events=events)
        result = summarize_human_effort(run, {})
        self.assertIsNone(result["estimated"]["prompt_time_ms"])

    def test_no_prompt_gives_none_prompt_time(self):
        """No user_message in the trace -> can't estimate prompt time -> None."""
        run = _make_run()
        result = summarize_human_effort(run, {})
        self.assertIsNone(result["estimated"]["prompt_time_ms"])

    def test_schema_version_matches_constants(self):
        """Top-level schema_version must also match constants.json."""
        run = _make_run()
        result = summarize_human_effort(run, {})
        constants = load_constants()
        self.assertEqual(result["schema_version"], constants["schema_version"])


# ---------------------------------------------------------------------------
# Group 10: summarize_human_effort -- observed approval wait
# The human_effort module also measures the actual time between approval
# request and decision, independent of the timing/spans module.
# ---------------------------------------------------------------------------

class TestHumanEffortApprovalWait(unittest.TestCase):
    def test_observed_wait_measured(self):
        """12 seconds between request and decision = 12000ms observed wait."""
        events = [
            _event(0, "approval_request", timestamp=_T0),
            _event(1, "approval_decision", timestamp=_T0 + timedelta(seconds=12),
                   decision="approve", source="harness"),
        ]
        run = _make_run(events=events)
        result = summarize_human_effort(run, {})
        self.assertAlmostEqual(result["observed_approval_wait_ms"], 12000.0)

    def test_observed_wait_none_when_no_approvals(self):
        """No approval events -> None (not 0, per missing_value_convention)."""
        run = _make_run()
        result = summarize_human_effort(run, {})
        self.assertIsNone(result["observed_approval_wait_ms"])


# ---------------------------------------------------------------------------
# Group 11: invalid input
# Both collectors must handle garbage gracefully -- the eval runner can't
# guarantee clean data from every provider adapter.
# ---------------------------------------------------------------------------

class TestInvalidInput(unittest.TestCase):
    def test_collect_timing_with_empty_dict(self):
        """Completely empty dict -> returns a dict with None wall clock."""
        result = collect_timing({}, {}, {})
        self.assertIsInstance(result, dict)
        self.assertIsNone(result["total_wall_clock_ms"])

    def test_collect_timing_malformed_timestamp(self):
        """Garbage in a timestamp field -> parse_iso returns None -> no span.
        The event is counted but can't produce a timed span."""
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=5))
        run["events"] = [{"seq": 0, "type": "tool_call", "timestamp": "GARBAGE", "tool": "bash"}]
        result = collect_timing(run, {}, {})
        self.assertIsInstance(result, dict)
        # No valid timestamp pair -> no spans counted
        self.assertEqual(result["tool_call_count"], 0)

    def test_duplicate_call_id_keeps_first(self):
        """When two tool_calls share a call_id, the first one is kept (not overwritten).
        This prevents silently losing timing data from the first call."""
        events = [
            _event(0, "tool_call", timestamp=_T0, tool="bash", call_id="c1"),
            _event(1, "tool_call", timestamp=_T0 + timedelta(seconds=5), tool="bash", call_id="c1"),
            _event(2, "tool_result", timestamp=_T0 + timedelta(seconds=3), call_id="c1"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=10), events=events)
        result = collect_timing(run, {}, {})
        # Should pair the first tool_call (t=0) with the result (t=3) = 3000ms
        self.assertAlmostEqual(result["tool_call_total_ms"], 3000.0)

    def test_summarize_effort_with_empty_dict(self):
        """Empty dict -> zero counts, not crashes."""
        result = summarize_human_effort({}, {})
        self.assertIsInstance(result, dict)
        self.assertEqual(result["approval_request_count"], 0)

    def test_sequential_pairing_without_call_ids(self):
        """Legacy adapters may not provide call_id. The fallback strategy pairs
        the i-th tool_call with the i-th tool_result in trace order."""
        events = [
            _event(0, "tool_call", timestamp=_T0, tool="bash"),
            _event(1, "tool_result", timestamp=_T0 + timedelta(seconds=2)),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=5), events=events)
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["tool_call_total_ms"], 2000.0)
        self.assertEqual(result["tool_call_count"], 1)


# ---------------------------------------------------------------------------
# Group 12: per-stage summary
# The optional "stages" key provides a detailed breakdown by category
# (tool calls vs approval waits), useful for diagnosing slow runs.
# ---------------------------------------------------------------------------

class TestPerStageSummary(unittest.TestCase):
    def test_stages_none_when_no_spans(self):
        """No tool calls or approvals -> stages is None (not empty dict)."""
        run = _make_run()
        result = collect_timing(run, {}, {})
        self.assertIsNone(result["stages"])

    def test_stages_has_tool_breakdown(self):
        """Two tool calls produce a tool category with count=2 and both spans listed."""
        events = [
            _event(0, "tool_call", timestamp=_T0, tool="bash", call_id="c1"),
            _event(1, "tool_result", timestamp=_T0 + timedelta(seconds=2), call_id="c1"),
            _event(2, "tool_call", timestamp=_T0 + timedelta(seconds=3), tool="read", call_id="c2"),
            _event(3, "tool_result", timestamp=_T0 + timedelta(seconds=4), call_id="c2"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=5), events=events)
        result = collect_timing(run, {}, {})
        self.assertIsNotNone(result["stages"])
        self.assertIn("tool", result["stages"])
        self.assertEqual(result["stages"]["tool"]["count"], 2)
        # Each span is listed individually with name and duration
        self.assertEqual(len(result["stages"]["tool"]["spans"]), 2)

    def test_stages_has_approval_breakdown(self):
        """One approval wait produces an approval_wait category."""
        events = [
            _event(0, "approval_request", timestamp=_T0),
            _event(1, "approval_decision", timestamp=_T0 + timedelta(seconds=10),
                   decision="approve", source="harness"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=15), events=events)
        result = collect_timing(run, {}, {})
        self.assertIn("approval_wait", result["stages"])
        self.assertEqual(result["stages"]["approval_wait"]["count"], 1)


# ---------------------------------------------------------------------------
# Group 13: real AgentRun/AgentEvent dataclass integration
# Verifies that _get()'s getattr path works with actual dataclass objects,
# not just the plain dicts used in all other tests.
# ---------------------------------------------------------------------------

class TestAgentRunDataclass(unittest.TestCase):
    def test_collect_timing_with_real_agent_run(self):
        """collect_timing works with an actual AgentRun dataclass, not just dicts."""
        from agents.base import AgentRun, AgentEvent
        t1 = _T0 + timedelta(seconds=1)
        t2 = _T0 + timedelta(seconds=4)
        run = AgentRun(
            provider="mock",
            arm="skill",
            status="completed",
            started_at=_iso(_T0),
            ended_at=_iso(_T0 + timedelta(seconds=5)),
            trace_completeness="complete",
            events=[
                AgentEvent(seq=0, type="tool_call", timestamp=_iso(t1),
                           tool="bash", call_id="c1", executed=True),
                AgentEvent(seq=1, type="tool_result", timestamp=_iso(t2),
                           call_id="c1", command="echo hi", exit_code=0),
            ],
        )
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["total_wall_clock_ms"], 5000.0)
        self.assertAlmostEqual(result["tool_call_total_ms"], 3000.0)
        self.assertEqual(result["tool_call_count"], 1)

    def test_summarize_effort_with_real_agent_run(self):
        """summarize_human_effort works with an actual AgentRun dataclass."""
        from agents.base import AgentRun, AgentEvent
        run = AgentRun(
            provider="mock",
            arm="skill",
            status="completed",
            trace_completeness="complete",
            events=[
                AgentEvent(seq=0, type="user_message", text="diagnose tenant",
                           source="harness", phase="initial"),
                AgentEvent(seq=1, type="approval_request", text="run kubectl?"),
                AgentEvent(seq=2, type="approval_decision", decision="approve",
                           source="harness"),
            ],
        )
        result = summarize_human_effort(run, {})
        self.assertEqual(result["approval_request_count"], 1)
        self.assertEqual(result["human_decision_count"], 1)
        self.assertEqual(result["manual_intervention_count"], 1)
        self.assertIsNotNone(result["estimated"]["prompt_time_ms"])


if __name__ == "__main__":
    unittest.main()
