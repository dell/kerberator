"""Offline tests for live Codex container isolation; no Docker/cluster required."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agents import codex_container as iso
from agents.adapter_common import IsolationError

DIGEST = "sha256:" + "a" * 64


class DockerArgvTests(unittest.TestCase):
    def test_mounts_are_explicit_and_admin_paths_absent(self):
        argv = ["codex", "exec", "--json", "--ignore-user-config", "--ignore-rules", "-c",
                'shell_environment_policy.set={KUBECONFIG="/home/evaluator/.kube/admin"}',
                "--", "diagnose"]
        output = iso._container_argv(argv, Path("/tmp/agent"), Path("/tmp/private-home"),
                                      Path("/tmp/read.kubeconfig"), DIGEST, "kerb-eval-abc")
        joined = " ".join(output)
        self.assertEqual(output[:2], ["docker", "run"])
        for requirement in ("--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                            "--network kind", "dst=/workspace", "dst=/home/agent",
                            "dst=/run/agent-kubeconfig,readonly"):
            self.assertIn(requirement, joined)
        self.assertNotIn("/home/evaluator", joined)
        self.assertNotIn("/var/run/docker.sock", joined)
        self.assertIn('shell_environment_policy.set={KUBECONFIG="/run/agent-kubeconfig"}', output)

    def test_rejects_unexpected_command(self):
        with self.assertRaises(IsolationError):
            iso._container_argv(["bash", "-c", "true"], Path("/tmp/a"), Path("/tmp/b"),
                                Path("/tmp/c"), DIGEST, "kerb-eval-abc")

    def test_live_without_image_fails_closed(self):
        class Request:
            mode = "live"
            agent_kubeconfig_path = "/tmp/does-not-matter"
            allowed_verbs = ("get",)
            workspace_dir = "/tmp"
        with patch.dict(os.environ, {"KERBERATOR_CODEX_CONTAINER_IMAGE": ""}):
            with self.assertRaisesRegex(IsolationError, "pinned"):
                with iso.live_codex_runner(Request()):
                    pass

    def test_image_must_be_immutable_digest(self):
        self.assertIsNone(iso._IMAGE.fullmatch("kerb-codex:latest"))
        self.assertIsNotNone(iso._IMAGE.fullmatch(DIGEST))
        self.assertIsNotNone(iso._IMAGE.fullmatch("my-registry/kerb-codex@" + DIGEST))


if __name__ == "__main__":
    unittest.main()
