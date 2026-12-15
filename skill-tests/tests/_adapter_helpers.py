"""Shared fixtures for the adapter tests. No real CLI, cluster or network."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from agents import adapter_common as common  # noqa: E402
from eval_runner import ExecutionRequest  # noqa: E402
from harness.approval import ApprovalDecision  # noqa: E402


def jsonl(*records: dict) -> str:
    return "\n".join(json.dumps(r) for r in records) + "\n"


class FakeRunner:
    """Stands in for run_cli: returns canned outputs in order, records each call."""

    def __init__(self, *outputs: common.CliResult):
        self.outputs = list(outputs)
        self.calls: list[dict] = []

    def __call__(self, argv, cwd, env, timeout):
        self.calls.append({"argv": list(argv), "cwd": cwd, "env": dict(env), "timeout": timeout})
        if not self.outputs:
            raise AssertionError("adapter made more CLI calls than the test expected")
        return self.outputs.pop(0)


def ok(stdout: str) -> common.CliResult:
    return common.CliResult(0, stdout, "")


class StubApprovals:
    """Approval callback that answers every request with one fixed decision."""

    def __init__(self, decision: str, text: str | None = None):
        self.decision, self.text, self.requests = decision, text, []

    def __call__(self, request):
        self.requests.append(request)
        return ApprovalDecision(request.request_id, self.decision, self.text)


class AdapterTestCase(unittest.TestCase):
    """Temp workspace, temp HOME for skill discovery, private trace folder."""

    provider = "claude"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.home = root / "home"
        self.home.mkdir()
        self.traces = root / "private-traces"
        patches = [patch.object(common, "USER_HOME", self.home),
                   patch.dict(os.environ, {common.TRACE_DIR_ENV: str(self.traces),
                                           "KUBECONFIG": "/evaluator/admin.kubeconfig"})]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def request(self, arm: str = "skill", **overrides) -> ExecutionRequest:
        values = dict(prompt="Is tenant demo ok?", provider=self.provider, arm=arm, model=None,
                      timeout_seconds=60.0, workspace_dir=str(self.workspace),
                      agent_context="kind-kerberator", namespace="kerberator-demo",
                      agent_kubeconfig_path="/private/agent.kubeconfig",
                      allowed_verbs=("get", "list"), skill_access=arm == "skill", run_id="run-1", mode="fixture")
        values.update(overrides)
        return ExecutionRequest(**values)

    def plant_skill(self, base: Path, rel: str = ".claude/skills") -> None:
        skill = base / rel / "kerberator-inspect"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: kerberator-inspect\n---\n")
