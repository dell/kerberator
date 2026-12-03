"""Shared utilities for the timing package.

Both spans.py and human_effort.py need ISO timestamp parsing, millisecond
calculation, duck-typing helpers, and access to constants.json. These
functions live here so they aren't duplicated across modules.
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Absolute path to constants.json, resolved relative to this file's location
_CONSTANTS_PATH = Path(__file__).resolve().parent / "constants.json"

# Module-level cache so we only read the file once per process
_CACHED_CONSTANTS: dict[str, Any] | None = None


def load_constants() -> dict[str, Any]:
    """Load constants.json and cache it. Every call after the first returns the cache."""
    global _CACHED_CONSTANTS
    if _CACHED_CONSTANTS is None:
        _CACHED_CONSTANTS = json.loads(_CONSTANTS_PATH.read_text(encoding="utf-8"))
    return copy.deepcopy(_CACHED_CONSTANTS)


def parse_iso(ts: str | None) -> datetime | None:
    """Parse an ISO 8601 timestamp string into a timezone-aware datetime.

    Returns None on None input or any parse error -- never raises.
    If the timestamp has no timezone info, we assume UTC, because the
    AgentEvent contract specifies ISO 8601 but some providers omit the zone.
    """
    if ts is None:
        return None
    try:
        dt = datetime.fromisoformat(ts)
        # Treat naive timestamps as UTC rather than failing
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, TypeError):
        # Malformed string -- return None so the caller can record it as missing
        return None


def ms_between(start: datetime | None, end: datetime | None) -> float | None:
    """Compute milliseconds between two datetimes.

    Returns None if either argument is None or the result would be negative
    (which indicates clock skew -- we don't trust negative durations).
    """
    if start is None or end is None:
        return None
    delta = (end - start).total_seconds() * 1000.0
    if delta < 0:
        # Negative duration means clocks disagree -- record as missing, not zero
        return None
    return delta


# ---------------------------------------------------------------------------
# Duck-typing helpers -- work with both AgentRun dataclasses and plain dicts
# ---------------------------------------------------------------------------

def get(obj: Any, key: str, default: Any = None) -> Any:
    """Read a field from either a dict or a dataclass/object."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def events_list(run: Any) -> list[Any]:
    """Extract the events list from an AgentRun or dict, defaulting to []."""
    raw = get(run, "events", [])
    return list(raw) if raw else []
