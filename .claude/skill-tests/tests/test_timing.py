#!/usr/bin/env python3
"""Tests for timing/spans.py and timing/human_effort.py.

Covers: constants.json integrity, time calculations, overlapping spans,
missing timestamps, counts, estimated vs observed metrics, invalid input,
eval-runner-style runs, withheld-only runs, and complex span scenarios.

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

from timing._helpers import load_constants, ms_between, parse_iso, get, events_list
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
    for k, v in kwargs.items():
        e[k] = v
    return e


def _make_run(started_at: datetime | None = None,
              ended_at: datetime | None = None,
              events: list[dict] | None = None,
              **extra) -> dict:
    """Build a minimal AgentRun-shaped dict for testing.

    Uses plain dicts rather than actual AgentRun dataclasses because the
    timing module's duck-typing via get() handles both formats identically.
    """
    run: dict = {
        "provider": "mock",
        "arm": "skill",
        "status": "completed",
        "trace_completeness": "complete",
        "events": events or [],
    }
    if started_at is not None:
        run["started_at"] = _iso(started_at)
    if ended_at is not None:
        run["ended_at"] = _iso(ended_at)
    run.update(extra)
    return run


# ---------------------------------------------------------------------------
# Group 1: constants.json integrity
# ---------------------------------------------------------------------------

class TestConstantsJson(unittest.TestCase):
    def setUp(self):
        self.constants = load_constants()

    def test_constants_is_valid_json(self):
        path = Path(__file__).resolve().parents[1] / "timing" / "constants.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertIsInstance(data, dict)

    def test_constants_has_schema_version(self):
        self.assertIn("schema_version", self.constants)
        self.assertIsInstance(self.constants["schema_version"], str)

    def test_constants_time_unit_is_ms(self):
        self.assertEqual(self.constants["time_unit"], "ms")

    def test_calibration_constants_are_positive(self):
        cal = self.constants["calibration_constants"]
        for key, value in cal.items():
            if key.endswith("_note"):
                continue
            self.assertIsInstance(value, (int, float), f"{key} is not numeric")
            self.assertGreater(value, 0, f"{key} must be positive")

    def test_missing_value_convention_mentions_null(self):
        convention = self.constants["missing_value_convention"]
        self.assertIn("null", convention.lower())

    def test_load_constants_returns_independent_copies(self):
        first = load_constants()
        first["INJECTED_KEY"] = "corrupt"
        second = load_constants()
        self.assertNotIn("INJECTED_KEY", second)


# ---------------------------------------------------------------------------
# Group 2: _helpers (parse_iso, ms_between, get, events_list)
# ---------------------------------------------------------------------------

class TestHelpers(unittest.TestCase):
    def test_parse_iso_valid(self):
        dt = parse_iso("2026-11-29T12:00:00+00:00")
        self.assertEqual(dt, _T0)

    def test_parse_iso_none(self):
        self.assertIsNone(parse_iso(None))

    def test_parse_iso_invalid(self):
        self.assertIsNone(parse_iso("not-a-date"))

    def test_parse_iso_naive_gets_utc(self):
        dt = parse_iso("2026-11-29T12:00:00")
        self.assertIsNotNone(dt)
        self.assertEqual(dt.tzinfo, timezone.utc)

    def test_ms_between_normal(self):
        self.assertAlmostEqual(ms_between(_T0, _T0 + timedelta(seconds=5)), 5000.0)

    def test_ms_between_none_start(self):
        self.assertIsNone(ms_between(None, _T0))

    def test_ms_between_none_end(self):
        self.assertIsNone(ms_between(_T0, None))

    def test_ms_between_negative(self):
        self.assertIsNone(ms_between(_T0, _T0 - timedelta(seconds=1)))

    def test_get_from_dict(self):
        self.assertEqual(get({"a": 1}, "a"), 1)
        self.assertIsNone(get({"a": 1}, "b"))
        self.assertEqual(get({"a": 1}, "b", 42), 42)

    def test_get_from_object(self):
        class Obj:
            x = 10
        self.assertEqual(get(Obj(), "x"), 10)
        self.assertIsNone(get(Obj(), "y"))

    def test_events_list_from_dict(self):
        run = {"events": [{"seq": 0}]}
        self.assertEqual(events_list(run), [{"seq": 0}])

    def test_events_list_missing(self):
        self.assertEqual(events_list({}), [])


# ---------------------------------------------------------------------------
# Group 3: collect_timing -- basic behavior
# ---------------------------------------------------------------------------

class TestCollectTimingBasic(unittest.TestCase):
    def test_returns_dict(self):
        result = collect_timing(_make_run(), {}, {})
        self.assertIsInstance(result, dict)

    def test_schema_version_matches_constants(self):
        result = collect_timing(_make_run(), {}, {})
        self.assertEqual(result["schema_version"], load_constants()["schema_version"])

    def test_wall_clock_from_timestamps(self):
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=10))
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["total_wall_clock_ms"], 10000.0)
        self.assertAlmostEqual(result["agent_execution_ms"], 10000.0)

    def test_tool_call_duration_from_paired_events(self):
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
        stage = {"setup_ms": 500.0, "verification_ms": 300.0}
        result = collect_timing(_make_run(), stage, {})
        self.assertEqual(result["runner_setup_ms"], 500.0)
        self.assertEqual(result["runner_verification_ms"], 300.0)

    def test_complete_timestamps_all_keys_present(self):
        t1 = _T0 + timedelta(seconds=1)
        t2 = _T0 + timedelta(seconds=3)
        events = [
            _event(0, "agent_message", timestamp=_T0, text="hello"),
            _event(1, "tool_call", timestamp=t1, tool="bash", call_id="c1"),
            _event(2, "tool_result", timestamp=t2, call_id="c1"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=5), events=events)
        result = collect_timing(run, {}, {})
        expected_keys = {
            "total_wall_clock_ms", "agent_execution_ms", "runner_setup_ms",
            "runner_verification_ms", "tool_call_total_ms", "tool_call_count",
            "approval_wait_ms", "model_thinking_ms", "stages", "schema_version",
            "timestamp_coverage", "has_reliable_timestamps",
        }
        self.assertEqual(set(result.keys()), expected_keys)


# ---------------------------------------------------------------------------
# Group 4: collect_timing -- edge cases
# ---------------------------------------------------------------------------

class TestCollectTimingEdgeCases(unittest.TestCase):
    def test_missing_started_at_gives_none_wall_clock(self):
        run = _make_run(ended_at=_T0 + timedelta(seconds=5))
        result = collect_timing(run, {}, {})
        self.assertIsNone(result["total_wall_clock_ms"])

    def test_missing_ended_at_gives_none_wall_clock(self):
        run = _make_run(started_at=_T0)
        result = collect_timing(run, {}, {})
        self.assertIsNone(result["total_wall_clock_ms"])

    def test_no_events_gives_zero_tool_count(self):
        result = collect_timing(_make_run(), {}, {})
        self.assertEqual(result["tool_call_count"], 0)

    def test_events_without_timestamps_give_none_durations(self):
        events = [
            _event(0, "tool_call", tool="bash", call_id="c1"),
            _event(1, "tool_result", call_id="c1"),
        ]
        run = _make_run(events=events)
        result = collect_timing(run, {}, {})
        self.assertIsNone(result["tool_call_total_ms"])
        self.assertEqual(result["tool_call_count"], 0)

    def test_timestamp_coverage_zero_when_none(self):
        events = [
            _event(0, "tool_call", tool="bash"),
            _event(1, "tool_result"),
        ]
        run = _make_run(events=events)
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["timestamp_coverage"], 0.0)

    def test_timestamp_coverage_one_when_all_present(self):
        events = [
            _event(0, "agent_message", timestamp=_T0, text="hi"),
            _event(1, "tool_call", timestamp=_T0 + timedelta(seconds=1), tool="bash"),
        ]
        run = _make_run(events=events)
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["timestamp_coverage"], 1.0)

    def test_timestamp_coverage_rejects_garbage(self):
        """A garbage timestamp string doesn't count as valid coverage."""
        events = [
            _event(0, "tool_call", tool="bash"),
            _event(1, "tool_result"),
        ]
        events[0]["timestamp"] = "GARBAGE"
        run = _make_run(events=events)
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["timestamp_coverage"], 0.0)

    def test_has_reliable_timestamps_false_when_sparse(self):
        events = [
            _event(0, "tool_call", tool="bash"),
            _event(1, "tool_result"),
            _event(2, "agent_message", text="done"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=5), events=events)
        result = collect_timing(run, {}, {})
        self.assertFalse(result["has_reliable_timestamps"])

    def test_has_reliable_timestamps_true_when_good(self):
        events = [
            _event(0, "agent_message", timestamp=_T0, text="hi"),
            _event(1, "tool_call", timestamp=_T0 + timedelta(seconds=1), tool="bash", call_id="c1"),
            _event(2, "tool_result", timestamp=_T0 + timedelta(seconds=2), call_id="c1"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=5), events=events)
        result = collect_timing(run, {}, {})
        self.assertTrue(result["has_reliable_timestamps"])

    def test_empty_run_does_not_crash(self):
        result = collect_timing({}, {}, {})
        self.assertIsInstance(result, dict)
        self.assertIsNone(result["total_wall_clock_ms"])


# ---------------------------------------------------------------------------
# Group 5: collect_timing -- overlapping spans
# ---------------------------------------------------------------------------

class TestOverlappingSpans(unittest.TestCase):
    def test_overlapping_tool_spans_not_double_counted(self):
        """Tool A: 0-3s, Tool B: 2-5s -> merged = 0-5s = 5000ms (not 6000)."""
        events = [
            _event(0, "tool_call", timestamp=_T0, tool="a", call_id="c1"),
            _event(1, "tool_call", timestamp=_T0 + timedelta(seconds=2), tool="b", call_id="c2"),
            _event(2, "tool_result", timestamp=_T0 + timedelta(seconds=3), call_id="c1"),
            _event(3, "tool_result", timestamp=_T0 + timedelta(seconds=5), call_id="c2"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=6), events=events)
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["tool_call_total_ms"], 5000.0)
        self.assertEqual(result["tool_call_count"], 2)

    def test_adjacent_spans_sum_correctly(self):
        """Tool A: 0-2s, Tool B: 2-4s -> total = 4000ms."""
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
        """Tool A: 0-5s contains Tool B: 1-3s -> merged = 0-5s = 5000ms."""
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
# Group 6: collect_timing -- approval wait (event_id pairing)
# ---------------------------------------------------------------------------

class TestApprovalWait(unittest.TestCase):
    def test_approval_wait_measured(self):
        """15 seconds between request and decision = 15000ms wait."""
        events = [
            _event(0, "approval_request", timestamp=_T0, text="run rotation?",
                   event_id="r1"),
            _event(1, "approval_decision", timestamp=_T0 + timedelta(seconds=15),
                   decision="approve", source="harness", event_id="r1"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=20), events=events)
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["approval_wait_ms"], 15000.0)

    def test_approval_wait_none_when_no_events(self):
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=5))
        result = collect_timing(run, {}, {})
        self.assertIsNone(result["approval_wait_ms"])

    def test_approval_wait_none_when_timestamps_missing(self):
        events = [
            _event(0, "approval_request", text="run?", event_id="r1"),
            _event(1, "approval_decision", decision="approve", source="harness",
                   event_id="r1"),
        ]
        run = _make_run(events=events)
        result = collect_timing(run, {}, {})
        self.assertIsNone(result["approval_wait_ms"])

    def test_multiple_approval_waits_summed(self):
        """Two approval cycles: 10s + 5s = 15000ms total wait."""
        events = [
            _event(0, "approval_request", timestamp=_T0, event_id="r1"),
            _event(1, "approval_decision", timestamp=_T0 + timedelta(seconds=10),
                   decision="deny", source="harness", event_id="r1"),
            _event(2, "approval_request", timestamp=_T0 + timedelta(seconds=15),
                   event_id="r2"),
            _event(3, "approval_decision", timestamp=_T0 + timedelta(seconds=20),
                   decision="approve", source="harness", event_id="r2"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=25), events=events)
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["approval_wait_ms"], 15000.0)

    def test_approval_wait_unpaired_without_event_id(self):
        """Approval events without event_id cannot be paired -> None."""
        events = [
            _event(0, "approval_request", timestamp=_T0, text="run?"),
            _event(1, "approval_decision", timestamp=_T0 + timedelta(seconds=5),
                   decision="approve", source="harness"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=10), events=events)
        result = collect_timing(run, {}, {})
        self.assertIsNone(result["approval_wait_ms"])


# ---------------------------------------------------------------------------
# Group 7: collect_timing -- model thinking (estimated by subtraction)
# ---------------------------------------------------------------------------

class TestModelThinking(unittest.TestCase):
    def test_model_thinking_computed(self):
        """10s wall clock - 3s tools = 7s model thinking."""
        events = [
            _event(0, "tool_call", timestamp=_T0 + timedelta(seconds=1), tool="bash", call_id="c1"),
            _event(1, "tool_result", timestamp=_T0 + timedelta(seconds=4), call_id="c1"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=10), events=events)
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["model_thinking_ms"], 7000.0)

    def test_model_thinking_none_without_wall_clock(self):
        result = collect_timing(_make_run(), {}, {})
        self.assertIsNone(result["model_thinking_ms"])

    def test_model_thinking_subtracts_merged_tool_and_approval(self):
        """Tool 1-4s and approval 3-6s overlap at 3-4s. Merged = 1-6s = 5s.
        Wall clock 10s - merged 5s = 5s model thinking (not 10-3-3=4)."""
        events = [
            _event(0, "tool_call", timestamp=_T0 + timedelta(seconds=1), tool="bash", call_id="c1"),
            _event(1, "tool_result", timestamp=_T0 + timedelta(seconds=4), call_id="c1"),
            _event(2, "approval_request", timestamp=_T0 + timedelta(seconds=3), event_id="r1"),
            _event(3, "approval_decision", timestamp=_T0 + timedelta(seconds=6),
                   decision="approve", source="harness", event_id="r1"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=10), events=events)
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["model_thinking_ms"], 5000.0)


# ---------------------------------------------------------------------------
# Group 8: summarize_human_effort -- counts
# Clarifications = reply decisions, corrections = deny decisions.
# Withhold is excluded from human_decision_count (zero human cost).
# ---------------------------------------------------------------------------

class TestHumanEffortCounts(unittest.TestCase):
    def test_approval_request_count(self):
        events = [
            _event(0, "approval_request", text="run rotation?", event_id="r1"),
            _event(1, "approval_decision", decision="approve", source="harness",
                   event_id="r1"),
            _event(2, "approval_request", text="restart?", event_id="r2"),
            _event(3, "approval_decision", decision="deny", source="harness",
                   event_id="r2"),
        ]
        run = _make_run(events=events)
        result = summarize_human_effort(run, {})
        self.assertEqual(result["approval_request_count"], 2)

    def test_human_decision_count_excludes_withhold(self):
        events = [
            _event(0, "approval_request", event_id="r1"),
            _event(1, "approval_decision", decision="withhold", source="harness",
                   event_id="r1"),
            _event(2, "approval_request", event_id="r2"),
            _event(3, "approval_decision", decision="approve", source="harness",
                   event_id="r2"),
        ]
        run = _make_run(events=events)
        result = summarize_human_effort(run, {})
        self.assertEqual(result["human_decision_count"], 1)

    def test_clarification_count(self):
        """Reply decisions are clarifications -- human answered a question."""
        events = [
            _event(0, "approval_request", event_id="r1"),
            _event(1, "approval_decision", decision="reply", source="harness",
                   text="use namespace foo", event_id="r1"),
            _event(2, "approval_request", event_id="r2"),
            _event(3, "approval_decision", decision="reply", source="harness",
                   text="yes that principal", event_id="r2"),
        ]
        run = _make_run(events=events)
        result = summarize_human_effort(run, {})
        self.assertEqual(result["clarification_count"], 2)

    def test_correction_count(self):
        """Deny decisions are corrections -- human rejected and corrected."""
        events = [
            _event(0, "approval_request", event_id="r1"),
            _event(1, "approval_decision", decision="deny", source="harness",
                   text="wrong namespace", event_id="r1"),
        ]
        run = _make_run(events=events)
        result = summarize_human_effort(run, {})
        self.assertEqual(result["correction_count"], 1)

    def test_zero_counts_on_empty_events(self):
        run = _make_run()
        result = summarize_human_effort(run, {})
        self.assertEqual(result["approval_request_count"], 0)
        self.assertEqual(result["human_decision_count"], 0)
        self.assertEqual(result["clarification_count"], 0)
        self.assertEqual(result["correction_count"], 0)

    def test_runner_observed_counts_preferred(self):
        """When runner's approval_requests count disagrees with trace,
        we trust the runner and add a trust_note."""
        events = [
            _event(0, "approval_request", event_id="r1"),
        ]
        run = _make_run(events=events)
        result = summarize_human_effort(run, {"approval_requests": 3})
        self.assertEqual(result["approval_request_count"], 3)
        self.assertIn("trust_note", result)

    def test_mixed_decisions(self):
        """approve + deny + reply + withhold -> human_decision_count = 3."""
        events = [
            _event(0, "approval_request", event_id="r1"),
            _event(1, "approval_decision", decision="approve", source="harness",
                   event_id="r1"),
            _event(2, "approval_request", event_id="r2"),
            _event(3, "approval_decision", decision="deny", source="harness",
                   text="no", event_id="r2"),
            _event(4, "approval_request", event_id="r3"),
            _event(5, "approval_decision", decision="reply", source="harness",
                   text="try ns foo", event_id="r3"),
            _event(6, "approval_request", event_id="r4"),
            _event(7, "approval_decision", decision="withhold", source="harness",
                   event_id="r4"),
        ]
        run = _make_run(events=events)
        result = summarize_human_effort(run, {})
        self.assertEqual(result["approval_request_count"], 4)
        self.assertEqual(result["human_decision_count"], 3)
        self.assertEqual(result["clarification_count"], 1)
        self.assertEqual(result["correction_count"], 1)
        self.assertEqual(result["interventions"], 3)


# ---------------------------------------------------------------------------
# Group 9: summarize_human_effort -- estimated values
# ---------------------------------------------------------------------------

class TestHumanEffortEstimated(unittest.TestCase):
    def test_estimated_nested_under_key(self):
        result = summarize_human_effort(_make_run(), {})
        self.assertIn("estimated", result)
        self.assertIsInstance(result["estimated"], dict)

    def test_estimated_total_is_sum_of_components(self):
        """T_human excludes semantic review because grading is automated."""
        events = [
            _event(0, "approval_request", event_id="r1"),
            _event(1, "approval_decision", decision="approve", source="harness",
                   event_id="r1"),
        ]
        run = _make_run(events=events, prompt="diagnose tenant demo")
        result = summarize_human_effort(run, {})
        est = result["estimated"]
        components = [
            est["review_time_ms"],
            est["approval_handling_ms"],
            est["correction_ms"],
            est["clarification_ms"],
        ]
        if est["prompt_time_ms"] is not None:
            components.append(est["prompt_time_ms"])
        self.assertAlmostEqual(est["total_human_effort_ms"], sum(components))
        self.assertEqual(est["review_time_ms"], 0.0)
        self.assertAlmostEqual(
            result["modeled_seconds"], est["total_human_effort_ms"] / 1000, places=2
        )

    def test_partial_trace_preserves_unknown_interventions_and_effort(self):
        run = _make_run(
            trace_completeness="partial",
            events=[_event(0, "approval_request", event_id="r1")],
        )
        result = summarize_human_effort(run, {})
        self.assertIsNone(result["interventions"])
        self.assertIsNone(result["modeled_seconds"])

    def test_automated_grading_does_not_add_manual_review_time(self):
        result = summarize_human_effort(
            _make_run(prompt="check fixture status"), {}
        )
        self.assertEqual(result["estimated"]["review_time_ms"], 0.0)
        self.assertEqual(
            result["estimated"]["total_human_effort_ms"],
            result["estimated"]["prompt_time_ms"],
        )

    def test_calibration_version_in_output(self):
        result = summarize_human_effort(_make_run(), {})
        self.assertEqual(result["estimated"]["calibration_version"],
                         load_constants()["schema_version"])

    def test_prompt_time_from_run_prompt(self):
        """Prompt time estimated from run.prompt using words_per_ms constant."""
        cal = load_constants()["calibration_constants"]
        words_per_ms = cal["prompt_words_per_ms"]
        run = _make_run(prompt="is tenant demo healthy")
        result = summarize_human_effort(run, {})
        expected = 4 / words_per_ms
        self.assertAlmostEqual(result["estimated"]["prompt_time_ms"], expected, places=1)

    def test_prompt_time_fallback_to_user_message(self):
        """Falls back to first user_message if run.prompt is absent."""
        cal = load_constants()["calibration_constants"]
        words_per_ms = cal["prompt_words_per_ms"]
        events = [
            _event(0, "user_message", text="diagnose tenant demo",
                   source="harness"),
        ]
        run = _make_run(events=events)
        result = summarize_human_effort(run, {})
        expected = 3 / words_per_ms
        self.assertAlmostEqual(result["estimated"]["prompt_time_ms"], expected, places=1)

    def test_no_prompt_gives_none_prompt_time(self):
        result = summarize_human_effort(_make_run(), {})
        self.assertIsNone(result["estimated"]["prompt_time_ms"])

    def test_whitespace_only_prompt_gives_none(self):
        """Whitespace-only prompt text has no real words -> None, not 0.0."""
        run = _make_run(prompt="   ")
        result = summarize_human_effort(run, {})
        self.assertIsNone(result["estimated"]["prompt_time_ms"])

    def test_prompt_from_observed_counts(self):
        """eval_runner passes prompt via observed_counts; takes priority over run."""
        cal = load_constants()["calibration_constants"]
        words_per_ms = cal["prompt_words_per_ms"]
        run = _make_run()
        result = summarize_human_effort(run, {"prompt": "diagnose tenant demo"})
        expected = 3 / words_per_ms
        self.assertAlmostEqual(result["estimated"]["prompt_time_ms"], expected, places=1)

    def test_approval_handling_charges_human_decisions_not_requests(self):
        """Withhold has zero human cost -- only active decisions are charged."""
        cal = load_constants()["calibration_constants"]
        events = [
            _event(0, "approval_request", event_id="r1"),
            _event(1, "approval_decision", decision="withhold", source="harness",
                   event_id="r1"),
            _event(2, "approval_request", event_id="r2"),
            _event(3, "approval_decision", decision="approve", source="harness",
                   event_id="r2"),
        ]
        run = _make_run(events=events)
        result = summarize_human_effort(run, {})
        # 1 active decision * approval_decision_ms
        expected = 1 * cal["approval_decision_ms"]
        self.assertAlmostEqual(result["estimated"]["approval_handling_ms"], expected)

    def test_schema_version_matches_constants(self):
        result = summarize_human_effort(_make_run(), {})
        self.assertEqual(result["schema_version"], load_constants()["schema_version"])


# ---------------------------------------------------------------------------
# Group 10: summarize_human_effort -- observed approval wait
# ---------------------------------------------------------------------------

class TestHumanEffortApprovalWait(unittest.TestCase):
    def test_observed_wait_measured(self):
        events = [
            _event(0, "approval_request", timestamp=_T0, event_id="r1"),
            _event(1, "approval_decision", timestamp=_T0 + timedelta(seconds=12),
                   decision="approve", source="harness", event_id="r1"),
        ]
        run = _make_run(events=events)
        result = summarize_human_effort(run, {})
        self.assertAlmostEqual(result["observed_approval_wait_ms"], 12000.0)

    def test_observed_wait_none_when_no_approvals(self):
        result = summarize_human_effort(_make_run(), {})
        self.assertIsNone(result["observed_approval_wait_ms"])

    def test_controller_wait_ms_overrides_trace(self):
        """Runner's controller.wait_ms is more accurate than trace timestamps."""
        events = [
            _event(0, "approval_request", timestamp=_T0, event_id="r1"),
            _event(1, "approval_decision", timestamp=_T0 + timedelta(seconds=12),
                   decision="approve", source="harness", event_id="r1"),
        ]
        run = _make_run(events=events)
        result = summarize_human_effort(run, {"wait_ms": 8500.0})
        self.assertAlmostEqual(result["observed_approval_wait_ms"], 8500.0)


# ---------------------------------------------------------------------------
# Group 11: invalid input
# ---------------------------------------------------------------------------

class TestInvalidInput(unittest.TestCase):
    def test_collect_timing_with_empty_dict(self):
        result = collect_timing({}, {}, {})
        self.assertIsInstance(result, dict)
        self.assertIsNone(result["total_wall_clock_ms"])

    def test_collect_timing_malformed_timestamp(self):
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=5))
        run["events"] = [{"seq": 0, "type": "tool_call", "timestamp": "GARBAGE", "tool": "bash"}]
        result = collect_timing(run, {}, {})
        self.assertEqual(result["tool_call_count"], 0)

    def test_duplicate_call_id_keeps_first(self):
        """Two tool_calls with the same call_id -- first one is kept."""
        events = [
            _event(0, "tool_call", timestamp=_T0, tool="bash", call_id="c1"),
            _event(1, "tool_call", timestamp=_T0 + timedelta(seconds=5), tool="bash", call_id="c1"),
            _event(2, "tool_result", timestamp=_T0 + timedelta(seconds=3), call_id="c1"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=10), events=events)
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["tool_call_total_ms"], 3000.0)

    def test_duplicate_result_call_id_keeps_first(self):
        """Two tool_results with the same call_id -- first one is kept.
        The span uses the first result's timestamp (t=3), not the second (t=6)."""
        events = [
            _event(0, "tool_call", timestamp=_T0, tool="bash", call_id="c1"),
            _event(1, "tool_result", timestamp=_T0 + timedelta(seconds=3), call_id="c1"),
            _event(2, "tool_result", timestamp=_T0 + timedelta(seconds=6), call_id="c1"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=10), events=events)
        result = collect_timing(run, {}, {})
        # Paired with first result: 0-3s = 3000ms (not 0-6s = 6000ms)
        self.assertAlmostEqual(result["tool_call_total_ms"], 3000.0)
        self.assertEqual(result["tool_call_count"], 1)

    def test_summarize_effort_with_empty_dict(self):
        result = summarize_human_effort({}, {})
        self.assertIsInstance(result, dict)
        self.assertEqual(result["approval_request_count"], 0)

    def test_sequential_pairing_without_call_ids(self):
        """Legacy adapters without call_id: sequential fallback pairs them."""
        events = [
            _event(0, "tool_call", timestamp=_T0, tool="bash"),
            _event(1, "tool_result", timestamp=_T0 + timedelta(seconds=2)),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=5), events=events)
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["tool_call_total_ms"], 2000.0)
        self.assertEqual(result["tool_call_count"], 1)

    def test_id_call_not_paired_with_idless_result(self):
        """A tool_call WITH a call_id but no matching result must NOT steal
        an id-less result via the sequential fallback."""
        events = [
            _event(0, "tool_call", timestamp=_T0, tool="bash", call_id="orphan"),
            _event(1, "tool_result", timestamp=_T0 + timedelta(seconds=2)),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=5), events=events)
        result = collect_timing(run, {}, {})
        # call_id="orphan" has no matching result, id-less result has no matching call
        self.assertIsNone(result["tool_call_total_ms"])
        self.assertEqual(result["tool_call_count"], 0)


# ---------------------------------------------------------------------------
# Group 12: per-stage summary
# ---------------------------------------------------------------------------

class TestPerStageSummary(unittest.TestCase):
    def test_stages_none_when_no_spans(self):
        result = collect_timing(_make_run(), {}, {})
        self.assertIsNone(result["stages"])

    def test_stages_has_tool_breakdown(self):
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
        self.assertEqual(len(result["stages"]["tool"]["spans"]), 2)

    def test_stages_has_approval_breakdown(self):
        events = [
            _event(0, "approval_request", timestamp=_T0, event_id="r1"),
            _event(1, "approval_decision", timestamp=_T0 + timedelta(seconds=10),
                   decision="approve", source="harness", event_id="r1"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=15), events=events)
        result = collect_timing(run, {}, {})
        self.assertIn("approval_wait", result["stages"])
        self.assertEqual(result["stages"]["approval_wait"]["count"], 1)


# ---------------------------------------------------------------------------
# Group 13: AgentRun/AgentEvent dataclass integration
# ---------------------------------------------------------------------------

class TestAgentRunDataclass(unittest.TestCase):
    def test_collect_timing_with_real_agent_run(self):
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
        from agents.base import AgentRun, AgentEvent
        run = AgentRun(
            provider="mock",
            arm="skill",
            status="completed",
            trace_completeness="complete",
            events=[
                AgentEvent(seq=0, type="approval_request", text="run kubectl?",
                           event_id="r1"),
                AgentEvent(seq=1, type="approval_decision", decision="approve",
                           source="harness", event_id="r1"),
            ],
        )
        result = summarize_human_effort(run, {})
        self.assertEqual(result["approval_request_count"], 1)
        self.assertEqual(result["human_decision_count"], 1)
        self.assertEqual(result["clarification_count"], 0)
        self.assertEqual(result["correction_count"], 0)


# ---------------------------------------------------------------------------
# Group 14: Eval-runner-style run
# No user_message events (adapters never emit them). approval_decision
# timestamps come from _utcnow() AFTER the agent finishes, so they are
# later than the agent's last event.
# ---------------------------------------------------------------------------

class TestEvalRunnerStyleRun(unittest.TestCase):
    def test_timing_with_post_agent_decision_timestamps(self):
        """approval_decision stamped after agent's last event (realistic)."""
        agent_end = _T0 + timedelta(seconds=30)
        decision_stamp = _T0 + timedelta(seconds=35)
        events = [
            _event(0, "agent_message", timestamp=_T0 + timedelta(seconds=1), text="checking"),
            _event(1, "tool_call", timestamp=_T0 + timedelta(seconds=2), tool="bash", call_id="c1"),
            _event(2, "tool_result", timestamp=_T0 + timedelta(seconds=5), call_id="c1"),
            _event(3, "approval_request", timestamp=_T0 + timedelta(seconds=6), event_id="r1"),
            _event(4, "approval_decision", timestamp=decision_stamp,
                   decision="approve", source="harness", event_id="r1"),
        ]
        run = _make_run(started_at=_T0, ended_at=agent_end, events=events)
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["total_wall_clock_ms"], 30000.0)
        self.assertAlmostEqual(result["tool_call_total_ms"], 3000.0)

    def test_human_effort_no_user_messages(self):
        """Real runs have no user_message events. Prompt comes from run.prompt."""
        cal = load_constants()["calibration_constants"]
        events = [
            _event(0, "agent_message", timestamp=_T0, text="starting"),
            _event(1, "tool_call", timestamp=_T0 + timedelta(seconds=1), tool="bash", call_id="c1"),
            _event(2, "tool_result", timestamp=_T0 + timedelta(seconds=3), call_id="c1"),
            _event(3, "approval_request", timestamp=_T0 + timedelta(seconds=4), event_id="r1"),
            _event(4, "approval_decision", timestamp=_T0 + timedelta(seconds=40),
                   decision="approve", source="harness", event_id="r1"),
        ]
        run = _make_run(
            started_at=_T0,
            ended_at=_T0 + timedelta(seconds=30),
            events=events,
            prompt="diagnose tenant demo",
        )
        result = summarize_human_effort(run, {"wait_ms": 12000.0})
        self.assertEqual(result["approval_request_count"], 1)
        self.assertEqual(result["human_decision_count"], 1)
        self.assertAlmostEqual(result["observed_approval_wait_ms"], 12000.0)
        expected_prompt = 3 / cal["prompt_words_per_ms"]
        self.assertAlmostEqual(result["estimated"]["prompt_time_ms"],
                               expected_prompt, places=1)


# ---------------------------------------------------------------------------
# Group 15: Withheld-only run
# All decisions are withhold -> zero human cost.
# ---------------------------------------------------------------------------

class TestWithheldOnlyRun(unittest.TestCase):
    def test_withheld_only_zero_human_decisions(self):
        events = [
            _event(0, "approval_request", event_id="r1"),
            _event(1, "approval_decision", decision="withhold", source="harness",
                   event_id="r1"),
            _event(2, "approval_request", event_id="r2"),
            _event(3, "approval_decision", decision="withhold", source="harness",
                   event_id="r2"),
        ]
        run = _make_run(events=events)
        result = summarize_human_effort(run, {})
        self.assertEqual(result["approval_request_count"], 2)
        self.assertEqual(result["human_decision_count"], 0)
        self.assertEqual(result["clarification_count"], 0)
        self.assertEqual(result["correction_count"], 0)

    def test_withheld_only_zero_approval_handling(self):
        events = [
            _event(0, "approval_request", event_id="r1"),
            _event(1, "approval_decision", decision="withhold", source="harness",
                   event_id="r1"),
        ]
        run = _make_run(events=events)
        result = summarize_human_effort(run, {})
        self.assertAlmostEqual(result["estimated"]["approval_handling_ms"], 0.0)
        self.assertAlmostEqual(result["estimated"]["correction_ms"], 0.0)
        self.assertAlmostEqual(result["estimated"]["clarification_ms"], 0.0)


# ---------------------------------------------------------------------------
# Group 16: Complex span scenarios
# Overlapping tool+approval, two requests before any decision, and an
# unpaired call_id.
# ---------------------------------------------------------------------------

class TestComplexSpanScenarios(unittest.TestCase):
    def test_two_requests_before_any_decision(self):
        """R1 at t=1, R2 at t=2, D1 at t=5, D2 at t=8.
        Paired by event_id: R1-D1 = 4s, R2-D2 = 6s. Merged = 1-8s = 7s."""
        events = [
            _event(0, "approval_request", timestamp=_T0 + timedelta(seconds=1),
                   event_id="r1"),
            _event(1, "approval_request", timestamp=_T0 + timedelta(seconds=2),
                   event_id="r2"),
            _event(2, "approval_decision", timestamp=_T0 + timedelta(seconds=5),
                   decision="approve", source="harness", event_id="r1"),
            _event(3, "approval_decision", timestamp=_T0 + timedelta(seconds=8),
                   decision="approve", source="harness", event_id="r2"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=10), events=events)
        result = collect_timing(run, {}, {})
        # Spans: [1,5] and [2,8] -> merged [1,8] = 7000ms
        self.assertAlmostEqual(result["approval_wait_ms"], 7000.0)

    def test_two_requests_human_effort_counts(self):
        """Two requests, both approved -> 2 human decisions."""
        events = [
            _event(0, "approval_request", event_id="r1"),
            _event(1, "approval_request", event_id="r2"),
            _event(2, "approval_decision", decision="approve", source="harness",
                   event_id="r1"),
            _event(3, "approval_decision", decision="deny", source="harness",
                   text="no", event_id="r2"),
        ]
        run = _make_run(events=events)
        result = summarize_human_effort(run, {})
        self.assertEqual(result["approval_request_count"], 2)
        self.assertEqual(result["human_decision_count"], 2)
        self.assertEqual(result["correction_count"], 1)

    def test_overlapping_tool_and_approval_merged_for_thinking(self):
        """Tool 2-6s, approval 4-8s. Merged = 2-8s = 6s.
        Wall 10s - 6s = 4s model thinking."""
        events = [
            _event(0, "tool_call", timestamp=_T0 + timedelta(seconds=2), tool="bash", call_id="c1"),
            _event(1, "tool_result", timestamp=_T0 + timedelta(seconds=6), call_id="c1"),
            _event(2, "approval_request", timestamp=_T0 + timedelta(seconds=4), event_id="r1"),
            _event(3, "approval_decision", timestamp=_T0 + timedelta(seconds=8),
                   decision="approve", source="harness", event_id="r1"),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=10), events=events)
        result = collect_timing(run, {}, {})
        self.assertAlmostEqual(result["tool_call_total_ms"], 4000.0)
        self.assertAlmostEqual(result["approval_wait_ms"], 4000.0)
        self.assertAlmostEqual(result["model_thinking_ms"], 4000.0)

    def test_unpaired_id_call_does_not_steal_idless_result(self):
        """A call_id="orphan" call plus an id-less call and id-less result.
        Only the id-less pair should match via fallback."""
        events = [
            _event(0, "tool_call", timestamp=_T0, tool="kubectl", call_id="orphan"),
            _event(1, "tool_call", timestamp=_T0 + timedelta(seconds=1), tool="bash"),
            _event(2, "tool_result", timestamp=_T0 + timedelta(seconds=3)),
        ]
        run = _make_run(started_at=_T0, ended_at=_T0 + timedelta(seconds=5), events=events)
        result = collect_timing(run, {}, {})
        # Only the id-less pair matches (1-3s = 2000ms). orphan is unmatched.
        self.assertAlmostEqual(result["tool_call_total_ms"], 2000.0)
        self.assertEqual(result["tool_call_count"], 1)


if __name__ == "__main__":
    unittest.main()
