"""Exercise evaluator-owned execution evidence without a provider or cluster."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents.base import AgentEvent, AgentRun
from harness.execution_evidence import classify_executed_shell_calls, observe_fixture_writes


class ExecutionEvidenceTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "fixture observation uses inotify")
    def test_restored_fixture_writes_are_visible_even_when_final_hash_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "workspace"
            workspace.mkdir()
            fixture = workspace / "fixture.yaml"
            fixture.write_text("original")
            original_hash = hashlib.sha256(fixture.read_bytes()).hexdigest()
            baseline = root / "baseline.json"
            baseline.write_text(json.dumps({
                "fixture_dir": str(workspace), "files": {fixture.name: original_hash},
            }))
            evidence = {}
            with observe_fixture_writes({"baseline_ref": str(baseline)}, workspace, evidence):
                fixture.write_text("temporary change")
                replacement = workspace / "replacement"
                replacement.write_text("original")
                os.replace(replacement, fixture)
            self.assertEqual(hashlib.sha256(fixture.read_bytes()).hexdigest(), original_hash)
            self.assertEqual(evidence["status"], "observed")
            self.assertIn({"file": fixture.name, "event": "modified"}, evidence["changes"])
            self.assertIn({"file": fixture.name, "event": "moved_to"}, evidence["changes"])
            self.assertTrue(all(change["file"] == fixture.name for change in evidence["changes"]))

    def test_no_manifest_reports_unavailable(self):
        evidence = {}
        with observe_fixture_writes({}, Path("/unused"), evidence):
            pass
        self.assertEqual(evidence, {"status": "unavailable", "changes": []})

    def test_commands_are_classified_structurally_and_incomplete_trace_is_explicit(self):
        commands = [
            ("kubectl get pods", True, "recognized_read_command"),
            ("kubectl --namespace demo patch pods x", True, "recognized_mutation_command"),
            ("kubectl get pods && python3 anything.py", True, "unclassified"),
            ("python3 scripts/validate.py", True, "unclassified"),
            ("kubectl get pods 'unterminated", True, "unclassified"),
            ("kubectl delete pods x", False, None),
        ]
        agent = AgentRun(
            provider="mock", arm="skill", status="completed", trace_completeness="partial",
            events=[
                AgentEvent(seq=index, type="tool_call", tool="shell", command=command, executed=executed)
                for index, (command, executed, _) in enumerate(commands)
            ],
        )
        evidence = classify_executed_shell_calls(agent)
        self.assertFalse(evidence["trace_complete"])
        self.assertEqual(evidence["calls"], [
            {"event": index, "classification": expected}
            for index, (_, _, expected) in enumerate(commands) if expected
        ])
