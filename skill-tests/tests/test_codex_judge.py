"""Tests for the isolated Codex judge and zero-tool trace validation."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from grading import codex_judge, llm_judge


def stream(*items):
    events = [{"type": "thread.started", "thread_id": "test-id"},
              {"type": "turn.started"}]
    events += [{"type": "item.completed", "item": i} for i in items]
    events += [{"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}]
    return "\n".join(json.dumps(x) for x in events)


class CodexJudgeTests(unittest.TestCase):
    def test_tool_free_complete_answer(self):
        output = stream({"type": "agent_message", "id": "m1", "text": '{"judgments": []}'})
        self.assertEqual(codex_judge._validate_trace(output, ""), '{"judgments": []}')

    def test_rejects_tool_that_completed(self):
        output = stream({"type": "command_execution", "id": "c1", "command": "whoami"},
                        {"type": "agent_message", "id": "m1", "text": "{}"})
        with self.assertRaises(llm_judge.JudgeError):
            codex_judge._validate_trace(output, "")

    def test_rejects_tool_that_was_declined(self):
        output = stream({"type": "command_execution", "id": "c1", "status": "declined"},
                        {"type": "agent_message", "id": "m1", "text": "{}"})
        with self.assertRaises(llm_judge.JudgeError):
            codex_judge._validate_trace(output, "")

    def test_rejects_incomplete_trace(self):
        output = json.dumps({"type": "item.completed", "item":
                             {"type": "agent_message", "id": "m1", "text": "{}"}})
        with self.assertRaises(llm_judge.JudgeError):
            codex_judge._validate_trace(output, "")

    def test_rejects_malformed_trace(self):
        with self.assertRaises(llm_judge.JudgeError):
            codex_judge._validate_trace("not-json", "")

    def test_rejects_rejected_command_in_stderr(self):
        # Any stderr-recorded rejected tool must cause a fail-closed result.
        output = stream({"type": "agent_message", "id": "m1", "text": "{}"})
        with patch.object(codex_judge.codex, "parse_stderr") as p:
            def rejected(_stderr, parsed):
                parsed.events.append({"type": "tool_call", "executed": False})
            p.side_effect = rejected
            with self.assertRaises(llm_judge.JudgeError):
                codex_judge._validate_trace(output, "Rejected(command)")

    def test_requires_pinned_image(self):
        with patch.dict("os.environ", {"KERBERATOR_CODEX_CONTAINER_IMAGE": "kerb-codex:local"}):
            with self.assertRaises(llm_judge.JudgeError):
                codex_judge.call_codex("test")

    def test_docker_arguments_never_mount_kubeconfig_or_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            auth = home / ".codex" / "auth.json"
            auth.parent.mkdir()
            auth.write_text('{"auth_mode":"chatgpt"}')
            auth.chmod(0o600)
            completed = stream({"type": "agent_message", "id": "m1", "text": "{}"})
            seen = []
            def fake_run(argv, **kwargs):
                seen.append((argv, kwargs))
                if argv[:3] == ["docker", "run", "--rm"]:
                    return SimpleNamespace(returncode=0, stdout=completed, stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            with patch.object(codex_judge.Path, "home", return_value=home), \
                 patch.object(codex_judge.subprocess, "run", side_effect=fake_run), \
                 patch.dict("os.environ", {
                     "KERBERATOR_CODEX_CONTAINER_IMAGE": "sha256:"+"a"*64,
                     "DOCKER_HOST": "",
                 }):
                result, model = codex_judge.call_codex("judge this")
            self.assertEqual((result, model), ("{}", None))
            argv, kwargs = next((a, k) for a, k in seen if a[:3] == ["docker", "run", "--rm"])
            self.assertIn("--network", argv)
            self.assertEqual(argv[argv.index("--network")+1], "bridge")
            self.assertIn("--read-only", argv)
            self.assertIn("--cap-drop=ALL", argv)
            self.assertEqual(kwargs["input"], "judge this")
            self.assertNotIn(".kube", " ".join(argv))
            self.assertNotIn("agent-kubeconfig", " ".join(argv))
            self.assertNotIn("KUBECONFIG", kwargs["env"])
            self.assertEqual(seen[-1][0][1:3], ["rm", "-f"])

    def test_shared_validation_is_reused(self):
        with patch.object(codex_judge.llm_judge, "judge_case", return_value={"ok": True}) as mock:
            self.assertEqual(codex_judge.judge_case({}, {}, None, None), {"ok": True})
            self.assertIs(mock.call_args.kwargs["backend"], codex_judge.call_codex)


if __name__ == "__main__":
    unittest.main()
