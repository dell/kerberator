"""Offline tests for the fail-closed, read-only live-agent identity preflight."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness.environment import (  # noqa: E402
    agent_write_permissions, external_credential_issues, exclusive_kind_trial, live_agent_preflight,
    recover_quarantined_kind, verify_local_kind,
)


class LiveAgentPreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()  # macOS: /var -> /private/var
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


class AgentWritePermissionsTests(unittest.TestCase):
    """The API server's own rules review decides read-only, not a config entry."""

    ENV = {"agent_kubeconfig_path": "/private/agent.kubeconfig", "agent_context": "kind-x",
           "kubeconfig_path": "/private/evaluator.kubeconfig", "context": "kind-x",
           "namespace": "kerberator-demo"}
    BASIC_USER = [
        {"verbs": ["create"], "apiGroups": ["authorization.k8s.io"],
         "resources": ["selfsubjectaccessreviews", "selfsubjectrulesreviews"]},
        {"verbs": ["create"], "apiGroups": ["authentication.k8s.io"], "resources": ["selfsubjectreviews"]},
    ]
    READ = [{"verbs": ["get", "list", "watch"], "apiGroups": [""], "resources": ["events", "pods"]}]
    DISCOVERY = [{"verbs": ["get"], "nonResourceURLs": ["/api", "/api/*", "/healthz"]}]

    def review(self, rules_by_ns, *, namespaces="kerberator-demo kerberator-system", incomplete=False,
               returncode=0, stdout=None, non_resource=None):
        calls = []

        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            if "namespaces" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout=namespaces, stderr="")
            namespace = json.loads(kwargs["input"])["spec"]["namespace"]
            rules = rules_by_ns.get(namespace, self.BASIC_USER) if isinstance(rules_by_ns, dict) else rules_by_ns
            body = stdout if stdout is not None else json.dumps({"status": {
                "resourceRules": rules, "incomplete": incomplete,
                "nonResourceRules": self.DISCOVERY if non_resource is None else non_resource}})
            return subprocess.CompletedProcess(argv, returncode, stdout=body, stderr="")

        return agent_write_permissions(self.ENV, run=run), calls

    def test_read_only_identity_in_every_namespace_passes(self):
        issues, calls = self.review(self.BASIC_USER + self.READ)
        self.assertEqual(issues, [])
        self.assertEqual(calls[0][0][:5], ["kubectl", "--kubeconfig", "/private/evaluator.kubeconfig",
                                           "--context", "kind-x"])
        reviewed = [json.loads(kw["input"])["spec"]["namespace"] for argv, kw in calls[1:]]
        self.assertEqual(reviewed, ["kerberator-demo", "kerberator-system"])
        self.assertTrue(all(argv[2] == "/private/agent.kubeconfig" for argv, _ in calls[1:]))

    def test_write_access_in_another_namespace_fails(self):
        issues, _ = self.review({"kerberator-demo": self.BASIC_USER + self.READ,
                                 "kerberator-system": self.BASIC_USER + [
                                     {"verbs": ["delete"], "apiGroups": [""], "resources": ["pods"]}]})
        self.assertIn("kerberator-system", " ".join(issues))
        self.assertNotIn("namespace kerberator-demo", " ".join(issues))

    def test_writes_wildcards_exec_proxy_and_secret_reads_fail(self):
        for rule in (
            {"verbs": ["patch"], "apiGroups": ["kerberator.dell.com"], "resources": ["tenants"]},
            {"verbs": ["delete"], "apiGroups": [""], "resources": ["events"]},
            {"verbs": ["*"], "apiGroups": ["*"], "resources": ["*"]},
            {"verbs": ["deletecollection"], "apiGroups": [""], "resources": ["pods"]},
            {"verbs": ["get"], "apiGroups": [""], "resources": ["pods/exec"]},
            {"verbs": ["get"], "apiGroups": [""], "resources": ["pods/attach"]},
            {"verbs": ["get"], "apiGroups": [""], "resources": ["nodes/proxy"]},
            {"verbs": ["get", "list"], "apiGroups": [""], "resources": ["secrets"]},
            {"verbs": ["get"], "apiGroups": [""], "resources": ["pods/*"]},
            {"verbs": ["create", "get"], "apiGroups": ["authorization.k8s.io"],
             "resources": ["selfsubjectaccessreviews"]},
            "not-a-rule",
            # RBAC matches wildcard resource names against every subresource.
            {"verbs": ["get"], "apiGroups": [""], "resources": ["*/exec"]},
            {"verbs": ["get"], "apiGroups": [""], "resources": ["*/proxy"]},
            {"verbs": ["get"], "apiGroups": [""], "resources": ["*/portforward"]},
            {"verbs": ["get"], "apiGroups": [""], "resources": ["services/proxy"]},
            {"verbs": ["get"], "apiGroups": [""], "resources": ["secrets/status"]},
        ):
            with self.subTest(rule=rule):
                issues, _ = self.review(self.READ + [rule], namespaces="kerberator-demo")
                self.assertIn("write or exec access", " ".join(issues))

    def test_malformed_rules_fail_closed_without_raising(self):
        for rule in (
            {"verbs": ["get"], "apiGroups": [""], "resources": [None]},
            {"verbs": [["get"]], "apiGroups": [""], "resources": ["pods"]},
            {"verbs": "get", "apiGroups": [""], "resources": ["pods"]},
            {"verbs": ["get"], "apiGroups": [None], "resources": ["pods"]},
            {"verbs": ["get"], "apiGroups": "", "resources": ["pods"]},
        ):
            with self.subTest(rule=rule):
                issues, _ = self.review(self.READ + [rule], namespaces="kerberator-demo")
                self.assertIn("write or exec access", " ".join(issues))
        for rule in ({"verbs": [["get"]]}, {"verbs": "get"}, {"verbs": [None]}, "x"):
            with self.subTest(non_resource=rule):
                issues, _ = self.review(self.READ, namespaces="kerberator-demo", non_resource=[rule])
                self.assertIn("non-resource URLs", " ".join(issues))

    def test_non_read_access_to_non_resource_urls_fails(self):
        issues, _ = self.review(self.READ, namespaces="kerberator-demo",
                                non_resource=[{"verbs": ["*"], "nonResourceURLs": ["*"]}])
        self.assertIn("non-resource URLs", " ".join(issues))

    def test_incomplete_unreadable_or_failed_reviews_fail_closed(self):
        for kwargs in ({"incomplete": True}, {"stdout": "not json"}, {"returncode": 1},
                       {"stdout": json.dumps({"status": {}})}, {"stdout": json.dumps({"status": "x"})},
                       {"namespaces": ""}):
            with self.subTest(**kwargs):
                issues, _ = self.review(self.READ, **kwargs)
                self.assertTrue(issues)

    def test_missing_identity_fails_without_calling_kubectl(self):
        calls = []
        issues = agent_write_permissions({}, run=lambda *a, **k: calls.append(a))
        self.assertTrue(issues)
        self.assertEqual(calls, [])



class ExternalCredentialTests(unittest.TestCase):
    """The kubeconfig pin only holds if credentials are embedded in the file."""

    ENV = {"kubeconfig_path": "/private/evaluator.kubeconfig", "context": "kind-x",
           "agent_kubeconfig_path": "/private/agent.kubeconfig", "agent_context": "kind-x"}
    EMBEDDED_USER = {"token": "redacted"}
    EMBEDDED_CLUSTER = {"server": "https://127.0.0.1:6443", "certificate-authority-data": "Q0E="}

    def check(self, user=None, cluster=None, *, returncode=0, stdout=None, extra=None):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            if returncode:
                raise subprocess.CalledProcessError(returncode, argv)
            config = {"contexts": [{"name": "kind-x", "context": {"user": "u", "cluster": "c"}}],
                      "users": [{"name": "u", "user": user or self.EMBEDDED_USER}],
                      "clusters": [{"name": "c", "cluster": cluster or self.EMBEDDED_CLUSTER}]}
            for key, entry in (extra or {}).items():
                config[key].append(entry)
            body = stdout if stdout is not None else json.dumps(config)
            return subprocess.CompletedProcess(argv, 0, stdout=body, stderr="")

        return external_credential_issues(self.ENV, run=run), calls

    def test_embedded_credentials_pass_without_api_requests(self):
        issues, calls = self.check()
        self.assertEqual(issues, [])
        self.assertEqual(len(calls), 2)
        # Whole file, not --minify: every context, user and cluster is inspected.
        self.assertTrue(all(argv[3:] == ["config", "view", "--raw", "-o", "json"] for argv in calls))

    def test_external_credential_references_fail(self):
        for user, cluster in (({"exec": {"command": "aws"}}, None),
                              ({"auth-provider": {"name": "oidc"}}, None),
                              ({"tokenFile": "/tmp/token"}, None),
                              ({"client-certificate": "/c.crt", "client-key-data": "x"}, None),
                              ({"client-certificate-data": "x", "client-key": "/c.key"}, None),
                              (None, {"server": "https://127.0.0.1:6443", "certificate-authority": "/ca"})):
            with self.subTest(user=user, cluster=cluster):
                issues, _ = self.check(user, cluster)
                self.assertIn("must embed its credentials", " ".join(issues))

    def test_second_context_user_or_cluster_fails(self):
        # An unchecked admin entry could be used with --context or --user.
        for extra in ({"contexts": {"name": "admin", "context": {"user": "a", "cluster": "c"}}},
                      {"users": {"name": "a", "user": {"tokenFile": "/tmp/admin"}}},
                      {"clusters": {"name": "c2", "cluster": self.EMBEDDED_CLUSTER}}):
            with self.subTest(extra=extra):
                issues, _ = self.check(extra=extra)
                self.assertIn("exactly one context", " ".join(issues))

    def test_wrong_context_name_fails(self):
        env = {**self.ENV, "agent_context": "kind-other"}
        run = lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout=json.dumps({
            "contexts": [{"name": "kind-x"}], "users": [{"user": self.EMBEDDED_USER}],
            "clusters": [{"cluster": self.EMBEDDED_CLUSTER}]}), stderr="")
        issues = external_credential_issues(env, run=run)
        self.assertEqual(issues, ["agent_kubeconfig_path must contain exactly one context "
                                  "(kind-other), one user and one cluster"])

    def test_unreadable_or_malformed_config_fails_closed(self):
        for kwargs, message in (({"returncode": 1}, "kubectl could not read"),
                                ({"stdout": "not json"}, "is not a readable kubeconfig"),
                                ({"stdout": json.dumps({"users": []})}, "exactly one context"),
                                ({"stdout": json.dumps({"contexts": [{"name": "kind-x"}],
                                                        "users": [{"user": "x"}],
                                                        "clusters": [{"cluster": {}}]})},
                                 "is not a readable kubeconfig")):
            with self.subTest(**kwargs):
                issues, _ = self.check(**kwargs)
                self.assertEqual(len(issues), 2)
                self.assertIn(message, issues[0])

    def test_missing_paths_fail_without_calling_kubectl(self):
        issues = external_credential_issues({}, run=lambda *a, **k: self.fail("kubectl called"))
        self.assertEqual(len(issues), 2)


if __name__ == "__main__":
    unittest.main()
