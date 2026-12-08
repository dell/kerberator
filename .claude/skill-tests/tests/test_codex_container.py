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
DOCKERFILE = Path(__file__).resolve().parents[1] / "containers" / "Dockerfile.codex"


class DockerRecipeTests(unittest.TestCase):
    def test_both_arms_get_runtime_tools_without_build_inputs(self):
        stages = DOCKERFILE.read_text().split("\nFROM ")
        self.assertEqual(len(stages), 3)
        builder, runtime = stages[1:]
        go_mod = DOCKERFILE.parents[3] / "go.mod"
        version = next(line.removeprefix("toolchain go") for line in go_mod.read_text().splitlines()
                       if line.startswith("toolchain go"))
        self.assertIn(f"golang:{version}-bookworm AS tools", builder)
        self.assertIn("GOTOOLCHAIN=local", builder)
        self.assertIn("go mod download && go mod verify", builder)
        self.assertIn("RUN --network=none CGO_ENABLED=0", builder)
        self.assertIn("go build -mod=readonly -trimpath -buildvcs=false", builder)
        self.assertIn("./cli/kubectl-krb/cmd/kubectl-krb", builder)
        self.assertIn("sha256sum --check --strict", builder)
        self.assertIn("--no-install-recommends ca-certificates python3", runtime)
        self.assertIn('npm install --global "@openai/codex@${CODEX_VERSION}"', runtime)
        self.assertIn("USER node", runtime)
        self.assertEqual(
            [line for line in runtime.splitlines() if line.startswith(("COPY ", "ADD "))],
            ["COPY --from=tools /out/kubectl /out/kubectl-krb /usr/local/bin/"],
        )
        self.assertEqual(
            [line for line in DOCKERFILE.with_name("Dockerfile.codex.dockerignore").read_text().splitlines()
             if line and not line.startswith("#")],
            ["**", "!go.mod", "!go.sum", "!cli/kubectl-krb/**", "!operator/api/v1alpha1/**",
             "!shared/events/**", "!shared/version/**"],
        )


class DockerArgvTests(unittest.TestCase):
    def test_mounts_are_explicit_and_admin_paths_absent(self):
        argv = ["codex", "exec", "--json", "--ignore-user-config", "--ignore-rules",
                "-c", 'sandbox_mode="workspace-write"',
                "-c", 'shell_environment_policy.set={KUBECONFIG="/home/evaluator/.kube/admin"}',
                "--", "diagnose"]
        output = iso._container_argv(argv, Path("/tmp/agent"), Path("/tmp/private-home"),
                                      Path("/tmp/read.kubeconfig"), DIGEST, "kerb-eval-abc")
        image_index = output.index(DIGEST)
        docker_args = output[:image_index]
        codex_args = output[image_index + 1:]

        self.assertIn('sandbox_mode="danger-full-access"', codex_args)
        self.assertNotIn('sandbox_mode="workspace-write"', codex_args)
        self.assertIn("--read-only", docker_args)
        self.assertIn("--cap-drop=ALL", docker_args)
        self.assertIn("--security-opt=no-new-privileges", docker_args)
        self.assertEqual(docker_args[docker_args.index("--user") + 1], f"{os.getuid()}:{os.getgid()}")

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

    def test_live_refuses_root_before_docker_or_kubeconfig_inspection(self):
        class Request:
            mode = "live"
            agent_kubeconfig_path = "/tmp/does-not-matter"
            allowed_verbs = ("get", "list")

        with (
            patch.dict(os.environ, {"KERBERATOR_CODEX_CONTAINER_IMAGE": DIGEST}),
            patch.object(iso.os, "getuid", return_value=0),
            patch.object(iso.subprocess, "run") as subprocess_run,
        ):
            with self.assertRaisesRegex(IsolationError, "non-root"):
                with iso.live_codex_runner(Request()):
                    pass
        subprocess_run.assert_not_called()

    def test_image_must_be_immutable_digest(self):
        self.assertIsNone(iso._IMAGE.fullmatch("kerb-codex:latest"))
        self.assertIsNotNone(iso._IMAGE.fullmatch(DIGEST))
        self.assertIsNotNone(iso._IMAGE.fullmatch("my-registry/kerb-codex@" + DIGEST))


if __name__ == "__main__":
    unittest.main()
