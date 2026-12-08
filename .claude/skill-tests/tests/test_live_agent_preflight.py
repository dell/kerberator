"""Offline tests for the fail-closed, read-only live-agent identity preflight."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness.environment import exclusive_kind_trial, live_agent_preflight, recover_quarantined_kind, verify_local_kind  # noqa: E402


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

    def test_kind_requires_independent_endpoint_and_ca_match(self):
        environment = {
            **self.environment, "context": "kind-team-test",
            "kind_cluster": "team-test", "is_disposable": True,
        }
        for alternate in ({}, {"server": "https://127.0.0.1:6444"},
                          {"certificate-authority-data": "wrong-ca"},
                          {"insecure-skip-tls-verify": True}):
            with self.subTest(alternate=alternate):
                def read(argv, **kwargs):
                    if argv[0] == "kind":
                        self.assertEqual(argv, ["kind", "get", "kubeconfig", "--name", "team-test"])
                        return subprocess.CompletedProcess(argv, 0, "kind-config", "")
                    cluster = {
                        "server": "https://127.0.0.1:6443",
                        "certificate-authority-data": "test-ca",
                    }
                    if "/dev/stdin" in argv:
                        self.assertEqual(kwargs["input"], "kind-config")
                    if str(self.agent_kubeconfig) in argv:
                        cluster.update(alternate)
                    config = {"clusters": [{"cluster": cluster}]}
                    return subprocess.CompletedProcess(argv, 0, json.dumps(config), "")

                if alternate:
                    with self.assertRaises(ValueError):
                        verify_local_kind(environment, run=read)
                else:
                    self.assertRegex(verify_local_kind(environment, run=read), r"^[a-f0-9]{64}$")

    def test_kind_trial_lock_is_exclusive_and_quarantines_after_failure(self):
        lock_directory = Path(self.tmp.name) / "locks"
        identity = "a" * 64
        with self.assertRaisesRegex(RuntimeError, "restore failed"):
            with exclusive_kind_trial(lock_directory, identity, verify_restored=lambda: True):
                with self.assertRaisesRegex(ValueError, "holds the Kind trial lock"):
                    with exclusive_kind_trial(lock_directory, identity, verify_restored=lambda: True):
                        self.fail("overlapping trial acquired lock")
                raise RuntimeError("restore failed")
        with self.assertRaisesRegex(ValueError, "did not complete verified restoration"):
            with exclusive_kind_trial(lock_directory, identity, verify_restored=lambda: True):
                self.fail("unrestored cluster was reused")
        for _ in range(2):
            with exclusive_kind_trial(lock_directory, "b" * 64, verify_restored=lambda: True):
                pass

    def test_unverified_restoration_quarantines_an_otherwise_successful_trial(self):
        directory = Path(self.tmp.name) / "locks"
        identity = "c" * 64

        def verify():
            with self.assertRaisesRegex(ValueError, "holds the Kind trial lock"):
                with exclusive_kind_trial(directory, identity, verify_restored=lambda: True):
                    self.fail("verification ran outside the trial lock")
            return False

        with self.assertRaisesRegex(ValueError, "restoration was not independently verified"):
            with exclusive_kind_trial(directory, identity, verify_restored=verify):
                pass
        with self.assertRaisesRegex(ValueError, "did not complete verified restoration"):
            with exclusive_kind_trial(directory, identity, verify_restored=lambda: True):
                self.fail("unverified trial released the cluster")

    def test_quarantine_recovery_uses_trial_lock_and_audits_release(self):
        directory = Path(self.tmp.name) / "locks"
        identity = "d" * 64
        marker = directory / f"{identity}.lock"
        audit = directory / "recovery.jsonl"
        with self.assertRaises(RuntimeError):
            with exclusive_kind_trial(directory, identity, verify_restored=lambda: True):
                raise RuntimeError
        kwargs = dict(verify_identity=lambda: identity, verify_restored=lambda: True, audit_path=audit)

        def restore(action):
            self.assertEqual(marker.read_bytes(), b"restore required\n")
            with self.assertRaisesRegex(ValueError, "holds the Kind trial lock"):
                recover_quarantined_kind(directory, identity, restore=self.fail, **kwargs)
            with self.assertRaisesRegex(ValueError, "holds the Kind trial lock"):
                with exclusive_kind_trial(directory, identity, verify_restored=lambda: True):
                    self.fail("trial entered during recovery")
            action("restore_fixture", lambda: None)

        recover_quarantined_kind(directory, identity, restore=restore, **kwargs)
        self.assertEqual(marker.read_bytes(), b"")
        self.assertEqual(audit.stat().st_mode & 0o777, 0o600)
        self.assertEqual([json.loads(line)["event"] for line in audit.read_text().splitlines()],
                         ["recovery_started", "action_started", "action_completed",
                          "restoration_verified", "quarantine_cleared"])
        with self.assertRaisesRegex(ValueError, "active quarantine"):
            recover_quarantined_kind(directory, identity, restore=self.fail, **kwargs)

    def test_quarantine_recovery_fails_closed(self):
        directory = Path(self.tmp.name) / "locks"
        identity = "e" * 64
        with self.assertRaises(ValueError):
            with exclusive_kind_trial(directory, identity, verify_restored=lambda: False):
                pass
        marker = directory / f"{identity}.lock"

        def unavailable():
            raise RuntimeError("verification unavailable")

        for name, identity_check, verifier, restore, error in (
            ("wrong", lambda: "f" * 64, lambda: True, self.fail, ValueError),
            ("incomplete", lambda: identity, lambda: False, lambda action: None, ValueError),
            ("error", lambda: identity, unavailable, lambda action: None, RuntimeError),
            ("changed", iter([identity, identity, "f" * 64]).__next__, lambda: True,
             lambda action: action("restore_fixture", self.fail), ValueError),
        ):
            with self.subTest(name=name):
                audit = directory / (name + ".jsonl")
                with self.assertRaises(error):
                    recover_quarantined_kind(directory, identity, verify_identity=identity_check,
                                             restore=restore, verify_restored=verifier, audit_path=audit)
                self.assertEqual(marker.read_bytes(), b"restore required\n")
                if audit.exists():
                    self.assertEqual(json.loads(audit.read_text().splitlines()[-1])["event"],
                                     "quarantine_retained")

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

    def test_failed_query_is_not_a_verified_rbac_denial(self):
        def unreachable_on_patch(argv, **kwargs):
            if "patch" in argv:
                return subprocess.CompletedProcess(argv, 1, "", "connection refused")
            return self.fake_run(argv, **kwargs)

        issues = live_agent_preflight(self.environment, run=unreachable_on_patch)
        self.assertTrue(any("no definitive authorization result" in issue for issue in issues))

    def test_evaluator_and_agent_cannot_share_a_hard_link(self):
        agent = Path(self.environment["agent_kubeconfig_path"])
        hard_link = agent.with_name("same-credential.kubeconfig")
        hard_link.hardlink_to(agent)
        self.environment["kubeconfig_path"] = str(hard_link)
        issues = live_agent_preflight(self.environment, run=self.fake_run)
        self.assertTrue(any("must be different" in issue for issue in issues))
        self.assertEqual(self.calls, [])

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
