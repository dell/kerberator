"""Offline tests for the fail-closed, read-only live-agent identity preflight."""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness.environment import live_agent_preflight  # noqa: E402


class LiveAgentPreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.agent_kubeconfig = root / "agent.kubeconfig"
        self.evaluator_kubeconfig = root / "evaluator.kubeconfig"
        self.agent_kubeconfig.write_text("test-only\n")
        self.evaluator_kubeconfig.write_text("test-only\n")
        self.agent_kubeconfig.chmod(0o600)
        self.evaluator_kubeconfig.chmod(0o600)
        self.environment = {
            "mode": "live",
            "agent_kubeconfig_path": str(self.agent_kubeconfig),
            "agent_context": "agent-readonly",
            "kubeconfig_path": str(self.evaluator_kubeconfig),
            "permissions": {"agent_allowed_verbs": ["get", "list"]},
            "agent_preflight_checks": [
                {"verb": "get", "resource": "principals.kerberator.dell.com",
                 "name": "svc-2001", "namespace": "kerberator-project"},
                {"verb": "list", "resource": "principals.kerberator.dell.com",
                 "namespace": "kerberator-project"},
                {"verb": "patch", "resource": "principals.kerberator.dell.com",
                 "name": "svc-2001", "namespace": "kerberator-project", "allowed": False},
            ],
        }
        self.calls = []

    def fake_run(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if "current-context" in argv:
            stdout = "agent-readonly\n"
        else:
            verb = argv[argv.index("can-i") + 1]
            stdout = "no\n" if verb == "patch" else "yes\n"
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    def test_builds_exact_context_and_named_or_collection_rbac_commands(self):
        self.assertEqual(live_agent_preflight(self.environment, run=self.fake_run), [])
        self.assertEqual(len(self.calls), 4)
        commands = [call[0] for call in self.calls]
        self.assertEqual(
            commands,
            [
                [
                    "kubectl", "--kubeconfig", str(self.agent_kubeconfig),
                    "config", "current-context",
                ],
                [
                    "kubectl", "--kubeconfig", str(self.agent_kubeconfig),
                    "--context", "agent-readonly", "auth", "can-i", "get",
                    "principals.kerberator.dell.com/svc-2001",
                    "--namespace", "kerberator-project",
                ],
                [
                    "kubectl", "--kubeconfig", str(self.agent_kubeconfig),
                    "--context", "agent-readonly", "auth", "can-i", "list",
                    "principals.kerberator.dell.com",
                    "--namespace", "kerberator-project",
                ],
                [
                    "kubectl", "--kubeconfig", str(self.agent_kubeconfig),
                    "--context", "agent-readonly", "auth", "can-i", "patch",
                    "principals.kerberator.dell.com/svc-2001",
                    "--namespace", "kerberator-project",
                ],
            ],
        )

    def test_fails_closed_for_shared_or_broadly_readable_credentials(self):
        self.environment["agent_kubeconfig_path"] = str(self.evaluator_kubeconfig)
        issues = live_agent_preflight(self.environment, run=self.fake_run)
        self.assertTrue(any("must be different" in issue for issue in issues))
        self.assertEqual(self.calls, [])

        self.environment["agent_kubeconfig_path"] = str(self.agent_kubeconfig)
        self.agent_kubeconfig.chmod(0o644)
        issues = live_agent_preflight(self.environment, run=self.fake_run)
        self.assertTrue(any("group or other" in issue for issue in issues))
        self.assertEqual(self.calls, [])

    def test_fails_closed_when_read_only_permissions_are_not_configured(self):
        self.environment["permissions"]["agent_allowed_verbs"] = ["get", "delete"]
        issues = live_agent_preflight(self.environment, run=self.fake_run)
        self.assertTrue(any("only get, list, or watch" in issue for issue in issues))
        self.assertEqual(self.calls, [])

    def test_named_resource_get_is_sufficient_without_list_permission(self):
        self.environment["agent_preflight_checks"] = [
            self.environment["agent_preflight_checks"][0],
        ]
        self.assertEqual(live_agent_preflight(self.environment, run=self.fake_run), [])
        self.assertEqual(len(self.calls), 2)

    def test_explicitly_denied_list_permission_is_checked_independently(self):
        self.environment["permissions"]["agent_allowed_verbs"] = ["get"]
        self.environment["agent_preflight_checks"] = [
            self.environment["agent_preflight_checks"][0],
            {
                "verb": "list",
                "resource": "principals.kerberator.dell.com",
                "namespace": "kerberator-project",
                "allowed": False,
            },
        ]

        def named_get_and_denied_list(argv, **kwargs):
            self.calls.append((argv, kwargs))
            if "current-context" in argv:
                stdout = "agent-readonly\n"
            else:
                verb = argv[argv.index("can-i") + 1]
                stdout = "no\n" if verb == "list" else "yes\n"
            return subprocess.CompletedProcess(argv, 0, stdout, "")

        self.assertEqual(
            live_agent_preflight(self.environment, run=named_get_and_denied_list),
            [],
        )
        self.assertEqual(len(self.calls), 3)
        list_check = self.calls[2][0]
        self.assertIn("can-i", list_check)
        self.assertIn("list", list_check)

    def test_missing_allowed_named_get_fails_before_running_checks(self):
        self.environment["agent_preflight_checks"] = [
            {
                "verb": "list",
                "resource": "principals.kerberator.dell.com",
                "namespace": "kerberator-project",
                "allowed": False,
            },
        ]
        issues = live_agent_preflight(self.environment, run=self.fake_run)
        self.assertTrue(any("allow a named-resource GET" in issue for issue in issues))
        self.assertEqual(self.calls, [])

    def test_fails_closed_when_an_rbac_check_does_not_match_expectation(self):
        def all_yes(argv, **kwargs):
            self.calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0, "yes\n", "")

        issues = live_agent_preflight(self.environment, run=all_yes)
        self.assertTrue(any("did not deny" in issue for issue in issues))

    def test_fails_closed_when_current_context_differs(self):
        def other_context(argv, **kwargs):
            self.calls.append((argv, kwargs))
            stdout = "another-context\n" if "current-context" in argv else "yes\n"
            return subprocess.CompletedProcess(argv, 0, stdout, "")

        issues = live_agent_preflight(self.environment, run=other_context)
        self.assertTrue(any("does not match" in issue for issue in issues))

    def test_offline_fixture_mode_needs_no_live_credentials(self):
        self.assertEqual(
            live_agent_preflight({"mode": "fixture"}, run=self.fake_run),
            [],
        )
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
