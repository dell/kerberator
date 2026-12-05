"""Advisory evidence collected by the evaluator, independent of agent output."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import json
import os
from pathlib import Path
import shlex
import struct
import sys

from agents.base import tool_kind
from grading.common import _is_mutating_parsed, _parse_segment

# inotify_event from linux/inotify.h. Watch directory entries so replace and
# restore operations on the same name are visible even when the inode changes.
_EVENT = struct.Struct("=iIII")
_CHANGES = {
    0x0002: "modified",
    0x0040: "moved_from",
    0x0080: "moved_to",
    0x0100: "created",
    0x0200: "deleted",
}
_WATCH_LOSS = 0x0400 | 0x0800 | 0x2000 | 0x4000 | 0x8000


def _fixture_directory(setup: dict, workspace: Path) -> tuple[Path, set[str]] | None:
    """Accept only a trusted setup hash manifest for files in the workspace."""
    ref = setup.get("baseline_ref")
    if not ref:
        return None
    baseline = json.loads(Path(ref).read_text(encoding="utf-8"))
    if not isinstance(baseline, dict):
        return None
    directory, files = baseline.get("fixture_dir"), baseline.get("files")
    if not isinstance(directory, str) or not isinstance(files, dict) or not files:
        return None
    directory = Path(directory).resolve(strict=True)
    if not directory.is_relative_to(workspace.resolve()) or not directory.is_dir():
        return None
    if any(Path(name).name != name or name in {"", ".", ".."} for name in files):
        return None
    return directory, set(files)


@contextmanager
def observe_fixture_writes(setup: dict, workspace: Path, evidence: dict):
    """Watch during adapter execution. Silence never establishes no writes."""
    evidence.update(status="unavailable", changes=[])
    fd = -1
    try:
        fixture = _fixture_directory(setup, workspace)
        if fixture is not None and sys.platform == "linux":
            directory, names = fixture
            libc = ctypes.CDLL(None, use_errno=True)
            fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
            if fd >= 0 and libc.inotify_add_watch(
                fd, os.fsencode(directory), sum(_CHANGES) | _WATCH_LOSS
            ) >= 0:
                evidence["status"] = "observing"
    except (AttributeError, OSError, ValueError):
        pass

    try:
        yield
    finally:
        if fd >= 0:
            try:
                if evidence["status"] == "observing":
                    _collect_file_events(fd, names, evidence)
            except OSError:
                evidence["status"] = "partial"
            finally:
                os.close(fd)


def _collect_file_events(fd: int, names: set[str], evidence: dict) -> None:
    evidence["status"] = "observed"
    changes = set()
    try:
        # Bound draining even if a process continues writing after adapter exit.
        for _ in range(64):
            data = os.read(fd, 65536)
            offset = 0
            while offset < len(data):
                _, mask, _, length = _EVENT.unpack_from(data, offset)
                offset += _EVENT.size
                name = os.fsdecode(data[offset:offset + length].split(b"\0", 1)[0])
                offset += length
                if mask & _WATCH_LOSS:
                    evidence["status"] = "partial"
                if name in names:
                    changes.update((name, label) for flag, label in _CHANGES.items() if mask & flag)
        evidence["status"] = "partial"
    except BlockingIOError:
        pass
    finally:
        evidence["changes"] = [{"file": name, "event": event} for name, event in sorted(changes)]


def _shell_shape(command: str | None) -> str:
    """Classify a narrow direct CLI shape and leave other shell opaque."""
    if not command or any(char in command for char in ";&|<>$`\n\r()"):
        return "unclassified"
    try:
        argv = shlex.split(command)
    except ValueError:
        return "unclassified"
    if not argv or argv[0] not in {"kubectl", "kubectl-krb", "helm"}:
        return "unclassified"
    parsed = _parse_segment(argv)
    if _is_mutating_parsed(parsed):
        return "recognized_mutation_command"
    if parsed["cli"] == "kubectl" and parsed["verb"] in {"get", "describe", "version"}:
        return "recognized_read_command"
    return "unclassified"


def classify_executed_shell_calls(agent) -> dict:
    """Record evidence coverage and trace references, with no command contents."""
    return {
        "trace_complete": bool(agent and agent.complete),
        "calls": [
            {"event": event.seq, "classification": _shell_shape(event.command)}
            for event in agent.events
            if event.type == "tool_call" and event.executed is True and tool_kind(event) == "shell"
        ] if agent else [],
    }
