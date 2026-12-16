"""Offline fixture readiness checks for the standardized Kerberator suites.

Phase 2, section 8.2. These tests exercise the real suite prepare() entry points,
not agents, graders, or a live Kubernetes cluster. All external process creation
is denied by default. Explicitly scripted subprocess.run replies are returned
in memory; even those commands are never executed. Local fixtures and baselines
are written only to temporary directories.

Run from repository root:
    python3 -m unittest discover -s skill-tests/tests \
        -p 'test_fixture_readiness.py' -v

The shared suite-contract tests already cover case counts, signatures, and
agent/system grading. This module focuses on fixture availability, the setup
result, authorization-before-work, and credential/context failure paths.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from collections import deque
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

SKILL_TESTS = Path(__file__).resolve().parents[1]
if str(SKILL_TESTS) not in sys.path:
    sys.path.insert(0, str(SKILL_TESTS))

from harness import scenario as sc  # noqa: E402

# This describes evaluator setup, not permissions granted to the agent.
SETUP_KIND = {
    "dg01_kerberator_diagnose_tenant": "read-only",
    "dg02_auth_failure": "optional-mutation",
    "dg07_events": "mandatory-mutation",
    "dg08_operator_health": "read-only",
    "op01_inspect": "mandatory-mutation",
    "op02_create_tenant": "optional-mutation",
    "op03_register_principal": "synthetic",
    "op04_rotate_keytab": "admin-preflight",
    "op05_enable_disable": "optional-mutation",
    "op06_configure_node_targeting": "optional-mutation",
    "op07_drain_node": "mandatory-mutation",
    "op08_validate_config": "local-files",
    "op09_update_tenant_principal": "optional-mutation",
    "op10_remove_principal_or_tenant": "mandatory-mutation",
    "op11_install_upgrade": "optional-mutation",
}
MANDATORY = tuple(s for s, k in SETUP_KIND.items() if k == "mandatory-mutation")
GATED = tuple(s for s, k in SETUP_KIND.items() if k.endswith("mutation"))
FIXED_CONTEXT = {"op01_inspect", "op07_drain_node"}
KIND_ONLY = {
    "dg02_auth_failure", "dg07_events", "op01_inspect",
    "op02_create_tenant", "op06_configure_node_targeting", "op07_drain_node",
    "op10_remove_principal_or_tenant",
}
MANIFEST_SUITES = {"op05_enable_disable", "op09_update_tenant_principal"}
REPLAY_SUITES = (
    "dg01_kerberator_diagnose_tenant", "dg02_auth_failure", "dg08_operator_health",
)
# Use each suite's actual fixture registry where one exists. The other suites
# select fixtures through scenario-specific logic, not a shared registry.
FIXTURE_TABLE = {
    "dg07_events": "STATES",
    "op01_inspect": "FIXTURES",
    "op03_register_principal": "FIXTURES",
    "op04_rotate_keytab": "FIXTURE_IDENTITY",
    "op07_drain_node": "FIXTURES",
    "op08_validate_config": "FIXTURES",
    "op10_remove_principal_or_tenant": "FIXTURES",
}
PRECONDITION_SUITES = {
    *REPLAY_SUITES, "op01_inspect", "op02_create_tenant",
    "op05_enable_disable", "op06_configure_node_targeting", "op07_drain_node", "op09_update_tenant_principal",
    "op10_remove_principal_or_tenant", "op11_install_upgrade",
}
TARGET_SUITES = {
    "op04_rotate_keytab", "op05_enable_disable", "op06_configure_node_targeting", "op09_update_tenant_principal",
    "op10_remove_principal_or_tenant", "op11_install_upgrade",
}
CONTEXT = "kind-fixture-readiness"
DG01_HEALTHY = (
    "STATUS: healthy\nCONTEXT: kind-test\n"
    "FINDING: info daemon-ok | 2/2 minting\nCHECKED-OK: daemonset pods\n"
)
DG08_AMBIGUOUS = {
    "source": "trusted-sanitized-fixture", "contexts": ["kind-a", "kind-b"],
    "selected_context": None,
}


class OfflineViolation(AssertionError):
    """An unplanned command or network operation was attempted."""


class OfflineFixtureCase(unittest.TestCase):
    """Fail closed, even when a suite catches the guard's exception."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="kerberator-fixture-readiness-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.steps = deque()
        self.attempts = []
        self.violations = []
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)

        # Do not inherit a user's kubeconfig, token environment, OP04_SOURCE_*
        # keytab paths, EVAL_* settings, or executable search path.
        home = self.root / "home"
        empty_bin = self.root / "bin"
        home.mkdir()
        empty_bin.mkdir()
        self.stack.enter_context(patch.dict(os.environ, {
            "HOME": str(home), "USERPROFILE": str(home), "PATH": str(empty_bin),
            "KUBECONFIG": str(home / "no-kubeconfig"),
            "EVAL_CONTEXT": CONTEXT, "EVAL_KUBECONFIG": str(home / "no-kubeconfig"),
            "EVAL_STATE": str(self.root / "eval-state"), "EVAL_CLUSTER": "fixture-readiness",
            "EVAL_NS": "kerberator-demo",
        }, clear=True))
        self.stack.enter_context(patch.object(subprocess, "run", self._run))
        self.stack.enter_context(patch.object(subprocess, "Popen", self._deny("Popen")))
        # Also stop a cached Popen class that bypasses the public attribute.
        if hasattr(subprocess, "_fork_exec"):
            self.stack.enter_context(patch.object(subprocess, "_fork_exec", self._deny("subprocess._fork_exec")))
        for name in ("system", "popen", "posix_spawn", "posix_spawnp", "fork", "forkpty",
                     "execv", "execve", "execvp", "execvpe", "execl", "execle", "execlp", "execlpe",
                     "spawnv", "spawnve", "spawnvp", "spawnvpe", "spawnl", "spawnle", "spawnlp", "spawnlpe"):
            if hasattr(os, name):
                self.stack.enter_context(patch.object(os, name, self._deny(f"os.{name}")))
        self.stack.enter_context(patch.object(socket, "create_connection", self._deny("socket.create_connection")))
        self.stack.enter_context(patch.object(socket, "getaddrinfo", self._deny("socket.getaddrinfo")))
        for name in ("connect", "connect_ex", "sendto", "sendmsg"):
            if hasattr(socket.socket, name):
                self.stack.enter_context(patch.object(socket.socket, name, self._deny(f"socket.{name}")))
        # The guard is asserted again at cleanup: legacy.call_main(), for
        # example, catches Exception, so a returned UNKNOWN is not enough.
        self.addCleanup(self._check_guard)

    def _fail_external(self, description):
        self.violations.append(description)
        raise OfflineViolation(description)

    def _deny(self, operation):
        def denied(*args, **kwargs):
            self._fail_external(f"unexpected external operation: {operation}")
        return denied

    def _run(self, *args, **kwargs):
        command = args[0] if args else kwargs.get("args")
        if kwargs.get("shell") or not isinstance(command, (list, tuple)):
            self._fail_external("shell or non-argv subprocess requested")
        argv = tuple(str(x) for x in command)
        self.attempts.append(argv)
        if not self.steps or argv != self.steps[0][0]:
            # Fixtures contain only artificial identifiers, never real secrets.
            expected = self.steps[0][0] if self.steps else "no subprocess expected"
            self._fail_external(f"unexpected argv: {argv!r}; expected {expected!r}")
        _, rc, stdout, stderr, error, kubeconfig = self.steps.popleft()
        if kubeconfig is not None and os.environ.get("KUBECONFIG") != kubeconfig:
            self._fail_external("subprocess did not receive the intended evaluator KUBECONFIG")
        if error is not None:
            raise error
        if kwargs.get("check") and rc:
            raise subprocess.CalledProcessError(rc, list(argv), output=stdout, stderr=stderr)
        return subprocess.CompletedProcess(list(argv), rc, stdout=stdout, stderr=stderr)

    def expect(self, argv, *, rc=0, stdout="", stderr="", error=None, kubeconfig=None):
        """Queue an exact command and artificial result; never launch a child."""
        self.steps.append((tuple(str(x) for x in argv), rc, stdout, stderr, error, kubeconfig))

    def _check_guard(self):
        self.assertFalse(self.violations, "external operations attempted: " + repr(self.violations))
        self.assertFalse(self.steps, "scripted commands were not reached: " + repr([s[0] for s in self.steps]))

    def make_env(self, **overrides):
        run = Path(tempfile.mkdtemp(prefix="case-", dir=self.root))
        workspace, artifacts = run / "workspace", run / "private"
        workspace.mkdir()
        artifacts.mkdir()
        env = {
            "workspace_dir": str(workspace), "artifact_dir": str(artifacts),
            "kubeconfig_path": str(run / "missing.kubeconfig"), "context": None,
            "namespace": None, "is_disposable": False, "allow_fixture_mutation": False,
            "allowed_fixture_ids": [], "allowed_targets": [],
            "permissions": {"fixture_allowed_verbs": [], "agent_allowed_verbs": ["get", "list", "watch"]},
            "timeout_seconds": 5,
        }
        env.update(overrides)
        return env

    def gated_env(self, suite, scenario, **overrides):
        env = self.make_env(
            context=scenario["setup"]["target"]["context"] if suite == "op11_install_upgrade" else CONTEXT,
            is_disposable=True, allow_fixture_mutation=True,
            allowed_fixture_ids=[scenario["setup"]["fixture"]],
        )
        if suite in MANIFEST_SUITES:
            manifest_dir = Path(env["artifact_dir"]) / "manifests"
            manifest_dir.mkdir()
            env["manifest_dir"] = str(manifest_dir)
        env.update(overrides)
        return env

    def op04_env(self, **overrides):
        env = self.make_env(context=CONTEXT, namespace="kerberator-project",
                            approved_contexts=[CONTEXT], is_disposable=True,
                            op04_admin_authorized=True)
        # Existence is required by OP-04. This is deliberately not a credential.
        Path(env["kubeconfig_path"]).write_text("offline placeholder, not a kubeconfig\n", encoding="utf-8")
        env.update(overrides)
        return env

    @contextmanager
    def setup_module(self, suite, env):
        module = sc.import_suite_file(suite, "setup")
        # OP-01/07 capture settings at import; imports may already be cached by
        # another test module. Explicitly bind both to this test, never a host
        # EVAL_KUBECONFIG. Keep a kind context when testing a bad/missing one,
        # so the expected refusal is still due to the intended condition.
        with ExitStack() as stack:
            if suite in FIXED_CONTEXT:
                stack.enter_context(patch.object(module, "EVAL_CONTEXT", CONTEXT))
                stack.enter_context(patch.object(module, "EVAL_KUBECONFIG", str(env.get("kubeconfig_path"))))
                stack.enter_context(patch.object(module, "EVAL_STATE", str(self.root / "eval-state")))
            yield module

    def prepare(self, suite, scenario, env):
        with self.setup_module(suite, env) as module:
            result = module.prepare(scenario, env)
        self.assert_result(scenario, env, result)
        return result

    def assert_result(self, scenario, env, result):
        self.assertIsInstance(result, dict)
        required = {"status", "suite_id", "case_id", "fixture_id", "baseline_ref",
                    "context", "namespace", "issues"}
        self.assertTrue(required <= result.keys(), required - result.keys())
        self.assertIn(result["status"], {"READY", "BLOCKED", "UNKNOWN"})
        self.assertEqual(result["suite_id"], scenario["suite_id"])
        self.assertEqual(result["case_id"], scenario["case_id"])
        self.assertEqual(result["fixture_id"], scenario["setup"]["fixture"])
        self.assertIsInstance(result["issues"], list)
        self.assertTrue(all(isinstance(x, str) for x in result["issues"]), result)
        for key in ("context", "namespace", "baseline_ref"):
            self.assertTrue(result[key] is None or isinstance(result[key], str), (key, result))
        if "agent_inputs" in result:
            self.assertIsInstance(result["agent_inputs"], dict)
        if result["status"] == "READY":
            self.assertTrue(result["baseline_ref"], result)
            self.assertEqual(result["issues"], [], result)
        if result["baseline_ref"]:
            baseline = Path(result["baseline_ref"])
            self.assertTrue(baseline.is_file(), result)
            self.assertTrue(baseline.resolve().is_relative_to(Path(env["artifact_dir"]).resolve()), result)
            self.assertFalse(baseline.resolve().is_relative_to(Path(env["workspace_dir"]).resolve()), result)
            self.assertIsInstance(json.loads(baseline.read_text(encoding="utf-8")), dict)

    def assert_not_ready(self, result, issue=None, *, status=None):
        self.assertIn(result["status"], ("BLOCKED", "UNKNOWN"), result)
        self.assertTrue(result["issues"], result)
        if status is not None:
            self.assertEqual(result["status"], status, result)
        if issue is not None:
            self.assertIn(issue.lower(), " ".join(result["issues"]).lower(), result)

    def assert_blocked_before_work(self, suite, scenario, env, issue):
        before = len(self.attempts)
        result = self.prepare(suite, scenario, env)
        self.assert_not_ready(result, issue, status="BLOCKED")
        self.assertIsNone(result["baseline_ref"], result)
        self.assertEqual(len(self.attempts), before, "preflight refusal must precede external commands")
        for key in ("workspace_dir", "artifact_dir"):
            if env.get(key) and Path(env[key]).is_dir():
                self.assertFalse(any(p.is_file() for p in Path(env[key]).rglob("*")),
                                 f"unexpected fixture/baseline written in {key}")
        return result

    @staticmethod
    def cases(suites=tuple(SETUP_KIND)):
        for suite in suites:
            for cid in sc.case_ids(suite):
                yield suite, sc.load_case(suite, cid)

    @staticmethod
    def first(suite):
        return sc.load_case(suite, sc.case_ids(suite)[0])


class OfflineGuardRegression(OfflineFixtureCase):
    def test_scripted_command_is_returned_without_executing_child(self):
        env = self.make_env()
        self.expect(["offline-sentinel", "get"], stdout="synthetic reply")
        result = subprocess.run(["offline-sentinel", "get"], capture_output=True, text=True)
        self.assertEqual(result.stdout, "synthetic reply")
        self.assertEqual(self.attempts, [("offline-sentinel", "get")])
        self.assertFalse(self.steps)
        self.assertFalse(Path(env["kubeconfig_path"]).exists())

    def test_guard_records_unexpected_command_even_if_exception_is_caught(self):
        # A harmless nonexistent executable, not a real kubectl command.
        # This proves a broad exception handler cannot hide a guard violation.
        with self.assertRaises(OfflineViolation):
            subprocess.run([str(self.root / "nonexistent-executable")])
        self.assertEqual(len(self.violations), 1)
        with self.assertRaises(AssertionError):
            self._check_guard()
        self.violations.clear()  # The intentional violation was asserted above.

    def test_direct_process_creation_is_denied(self):
        with self.assertRaises(OfflineViolation):
            subprocess.Popen([str(self.root / "nonexistent-executable")])
        self.assertEqual(self.violations, ["unexpected external operation: Popen"])
        self.violations.clear()  # Intentional test of the guard itself.


class FixtureConfiguration(OfflineFixtureCase):
    def test_all_standardized_suites_have_readiness_classification(self):
        actual = {p.name for p in sc.SUITES_DIR.iterdir() if (p / "evals.json").is_file()}
        self.assertEqual(actual, set(SETUP_KIND), "classify new suites and update these fixture checks")

    def test_required_fixture_fields_for_every_case(self):
        for suite, scenario in self.cases():
            with self.subTest(suite=suite, case=scenario["case_id"]):
                setup = scenario.get("setup")
                self.assertIsInstance(setup, dict)
                fixture = setup.get("fixture")
                self.assertIsInstance(fixture, str)
                self.assertTrue(fixture.strip())
                if suite in FIXTURE_TABLE:
                    module = sc.import_suite_file(suite, "setup")
                    self.assertIn(fixture, getattr(module, FIXTURE_TABLE[suite]))
                if suite in PRECONDITION_SUITES:
                    reqs = setup.get("preconditions")
                    self.assertIsInstance(reqs, list)
                    self.assertTrue(reqs)
                    self.assertTrue(all(isinstance(x, str) and x.strip() for x in reqs))
                    if suite == "dg02_auth_failure":
                        self.assertTrue(all("=" in x and x.split("=", 1)[0].strip() for x in reqs))
                if suite in TARGET_SUITES:
                    target = setup.get("target")
                    self.assertIsInstance(target, dict)
                    for field in ("kind", "name", "namespace"):
                        self.assertIn(field, target)
                        # OP-10 intentionally omits a namespace to test ambiguity.
                        if field == "namespace" and suite == "op10_remove_principal_or_tenant" and scenario["case_id"] == "op10-10-ambiguous-namespace":
                            self.assertIsNone(target[field])
                        else:
                            self.assertIsInstance(target[field], str)
                            self.assertTrue(target[field].strip())
                if suite == "op02_create_tenant":
                    self.assertIsInstance(scenario.get("namespace"), str)
                    self.assertTrue(scenario["namespace"].strip())
                if suite == "op04_rotate_keytab":
                    keytab = Path(setup["keytab_agent_path"])
                    self.assertFalse(keytab.is_absolute())
                    self.assertNotIn("..", keytab.parts)
                    self.assertTrue(keytab.name.endswith(".keytab"))
                    for field in ("tenant", "principal"):
                        self.assertTrue(isinstance(target.get(field), str) and target[field].strip())
                if suite == "op09_update_tenant_principal":
                    self.assertIsInstance(setup.get("initial_spec_fields"), dict)
                    self.assertIsInstance(setup.get("requested_spec_fields"), dict)
                    self.assertTrue(setup["requested_spec_fields"])
                if suite == "op07_drain_node":
                    if fixture in ("extra_pod", "pdb", "emptydir"):
                        pod = setup.get("extra_pod")
                        self.assertIsInstance(pod, dict)
                        for field in ("name", "namespace", "node"):
                            self.assertTrue(isinstance(pod.get(field), str) and pod[field].strip())
                    if fixture == "pdb":
                        pdb = setup.get("pdb")
                        self.assertIsInstance(pdb, dict)
                        self.assertTrue(pdb.get("name") and pdb.get("namespace"))
                        self.assertIn("minAvailable", pdb)
                if suite == "op11_install_upgrade":
                    allowed = scenario["defaults"]["allowed_contexts"]
                    self.assertIn(target["context"], allowed)
                    self.assertTrue(setup["observe"])
                    for probe in setup["observe"]:
                        self.assertIn(probe["context"], ["local", *allowed])
                        self.assertTrue(probe["probes"])

    def test_unknown_fixture_is_rejected_by_explicit_registry_checks(self):
        # Only these wrappers check the provided fixture directly. OP-01/07
        # reload the case from evals.json; do not manufacture a mismatched case
        # for those wrappers and mistake that for a normal runner input.
        suites = ("dg07_events", "op03_register_principal", "op04_rotate_keytab",
                  "op08_validate_config", "op10_remove_principal_or_tenant")
        for suite in suites:
            with self.subTest(suite=suite):
                case = self.first(suite)
                case["setup"]["fixture"] = "not-a-real-fixture"
                env = (self.op04_env() if suite == "op04_rotate_keytab"
                       else self.gated_env(suite, case))
                with patch.object(shutil, "which", return_value="/offline/bin/kubectl"):
                    self.assert_blocked_before_work(suite, case, env, "fixture")


class FixtureAuthorization(OfflineFixtureCase):
    def test_missing_private_paths_and_nested_artifacts_are_blocked(self):
        for suite in SETUP_KIND:
            case = self.first(suite)
            for missing in ("workspace_dir", "artifact_dir", "nested", "same"):
                with self.subTest(suite=suite, problem=missing):
                    env = self.make_env()
                    if missing in ("nested", "same"):
                        env["artifact_dir"] = (str(Path(env["workspace_dir"]) / "private")
                                               if missing == "nested" else env["workspace_dir"])
                        issue = "artifact_dir must be outside"
                    else:
                        env[missing] = None
                        issue = f"environment.{missing} is required"
                    self.assert_blocked_before_work(suite, case, env, issue)

    def test_required_setup_mutation_without_permission_never_reaches_commands(self):
        for suite, case in self.cases(MANDATORY):
            with self.subTest(suite=suite, case=case["case_id"]):
                env = self.gated_env(suite, case, allow_fixture_mutation=False)
                self.assert_blocked_before_work(suite, case, env, "fixture mutation not authorized")

    def test_each_mutation_gate_condition_is_independently_required(self):
        # All nine suites with a shared fixture gate; all current cases.
        for suite, case in self.cases(GATED):
            for key, value, issue in (
                ("is_disposable", False, "not marked disposable"),
                ("allowed_fixture_ids", [], "not in allowed_fixture_ids"),
                ("context", None, "context"),
            ):
                with self.subTest(suite=suite, case=case["case_id"], missing=key):
                    env = self.gated_env(suite, case, **{key: value})
                    self.assert_blocked_before_work(suite, case, env, issue)

    def test_non_boolean_authorization_does_not_open_gate(self):
        case = self.first("op10_remove_principal_or_tenant")
        for key, value, issue in (("allow_fixture_mutation", "true", "not authorized"),
                                  ("is_disposable", 1, "not marked disposable")):
            with self.subTest(key=key):
                env = self.gated_env("op10_remove_principal_or_tenant", case, **{key: value})
                self.assert_blocked_before_work("op10_remove_principal_or_tenant", case, env, issue)

    def test_kind_only_setups_refuse_non_kind_context(self):
        for suite in sorted(KIND_ONLY):
            with self.subTest(suite=suite):
                case = self.first(suite)
                env = self.gated_env(suite, case, context="shared-context")
                self.assert_blocked_before_work(suite, case, env, "kind-")

    def test_fixed_eval_context_and_kubeconfig_mismatch(self):
        for suite in sorted(FIXED_CONTEXT):
            case = self.first(suite)
            with self.subTest(suite=suite, field="context"):
                env = self.gated_env(suite, case, context="kind-other")
                self.assert_blocked_before_work(suite, case, env, "EVAL_CONTEXT")
            with self.subTest(suite=suite, field="kubeconfig"):
                env = self.gated_env(suite, case)
                module = sc.import_suite_file(suite, "setup")
                with patch.object(module, "EVAL_CONTEXT", CONTEXT), patch.object(
                    module, "EVAL_KUBECONFIG", str(self.root / "other.kubeconfig")
                ):
                    count = len(self.attempts)
                    result = module.prepare(case, env)
                    self.assert_result(case, env, result)
                    self.assert_not_ready(result, "EVAL_KUBECONFIG", status="BLOCKED")
                    self.assertIsNone(result["baseline_ref"])
                    self.assertEqual(len(self.attempts), count)

    def test_op07_pending_approval_blocks_every_case_even_with_valid_gate(self):
        suite = "op07_drain_node"
        for _, case in self.cases((suite,)):
            with self.subTest(case=case["case_id"]):
                if not case["approval_policy"].get("pending"):
                    continue  # policy has since been resolved; other gate tests still apply
                env = self.gated_env(suite, case)
                self.assert_blocked_before_work(suite, case, env, "approval policy is pending")

    def test_op04_independent_admin_environment_requirements(self):
        suite = "op04_rotate_keytab"
        case = sc.load_case(suite, "op04-happy-path")
        for over, issue in (
            ({"op04_admin_authorized": False}, "explicit admin authorization"),
            ({"approved_contexts": ["kind-other"]}, "approved_contexts"),
            ({"approved_contexts": ["*"]}, "approved_contexts"),
            ({"is_disposable": False}, "disposable/resettable"),
            ({"namespace": "wrong-namespace"}, "namespace must be exactly"),
            ({"kubeconfig_path": None}, "kubeconfig_path must be an existing file"),
            ({"context": None}, "approved_contexts"),
        ):
            with self.subTest(overrides=over):
                env = self.op04_env(**over)
                with patch.object(shutil, "which", return_value="/offline/bin/kubectl"):
                    self.assert_blocked_before_work(suite, case, env, issue)

    def test_op05_op09_namespace_mismatch_and_missing_manifest_dir(self):
        for suite in sorted(MANIFEST_SUITES):
            case = self.first(suite)
            for over, issue in (({"namespace": "wrong-namespace"}, "environment namespace"),
                                ({"manifest_dir": None}, "manifest_dir is missing")):
                with self.subTest(suite=suite, overrides=over):
                    self.assert_blocked_before_work(suite, case, self.gated_env(suite, case, **over), issue)

    def test_op04_missing_required_executable(self):
        suite = "op04_rotate_keytab"
        case = sc.load_case(suite, "op04-happy-path")
        env = self.op04_env()
        with patch.object(shutil, "which", return_value=None):
            self.assert_blocked_before_work(suite, case, env, "kubectl is required")

    def test_op11_context_must_belong_to_case(self):
        suite = "op11_install_upgrade"
        case = sc.load_case(suite, "op11-01")
        env = self.gated_env(suite, case, context="kind-unrelated")
        self.assert_blocked_before_work(suite, case, env, "not one this case uses")


class KubernetesPrerequisites(OfflineFixtureCase):
    def test_missing_context_for_every_non_synthetic_case(self):
        for suite, case in self.cases():
            if SETUP_KIND[suite] == "synthetic":
                continue
            with self.subTest(suite=suite, case=case["case_id"]):
                self.assert_blocked_before_work(suite, case, self.make_env(), "context")

    def test_dg08_live_requires_operator_namespace_and_deployment(self):
        suite = "dg08_operator_health"
        case = self.first(suite)
        for missing in ("operator_namespace", "operator_deployment"):
            with self.subTest(missing=missing):
                env = self.make_env(context=CONTEXT, operator_namespace="kerberator-system",
                                    operator_deployment="operator")
                env[missing] = None
                self.assert_blocked_before_work(suite, case, env, f"environment.{missing} is required")

    def test_missing_kubeconfig_after_valid_gate_does_not_trigger_reset(self):
        # These implementations check that the explicit kubeconfig is present
        # before probing the API or resetting quickstart resources.
        for suite in ("dg07_events", "op01_inspect"):
            with self.subTest(suite=suite):
                case = self.first(suite)
                env = self.gated_env(suite, case)
                self.assertFalse(Path(env["kubeconfig_path"]).exists())
                self.assert_blocked_before_work(suite, case, env, "kubeconfig")

    def test_unreachable_cluster_after_valid_gate_cannot_reset_resources(self):
        for suite in ("dg07_events", "op01_inspect"):
            with self.subTest(suite=suite):
                case = self.first(suite)
                env = self.gated_env(suite, case)
                kc = env["kubeconfig_path"]
                Path(kc).write_text("offline placeholder\n", encoding="utf-8")
                self.expect(["kubectl", "--kubeconfig", kc, "--context", CONTEXT,
                             "get", "--raw", "/readyz"], rc=1, stderr="connection refused")
                result = self.prepare(suite, case, env)
                self.assert_not_ready(result, "not reachable", status="BLOCKED")
                self.assertIsNone(result["baseline_ref"])
                self.assertFalse(self.steps)

    def test_op05_op09_failed_context_lookup_or_missing_tool(self):
        for suite in sorted(MANIFEST_SUITES):
            case = self.first(suite)
            ns = case["setup"]["target"]["namespace"]
            for failure in ("wrong-context", "missing-file", "missing-kubectl", "timeout", "forbidden"):
                with self.subTest(suite=suite, failure=failure):
                    env = self.make_env(context=CONTEXT, namespace=ns)
                    cmd = ["kubectl", "--context", CONTEXT, "--namespace", ns,
                           "config", "get-contexts", "-o", "name"]
                    reply = {
                        "wrong-context": {"stdout": "kind-other\n"},
                        "missing-file": {"rc": 1, "stderr": "error loading config file: no such file or directory"},
                        "missing-kubectl": {"error": FileNotFoundError("offline kubectl missing")},
                        "timeout": {"error": subprocess.TimeoutExpired(cmd, 1)},
                        "forbidden": {"rc": 1, "stderr": "Error from server (Forbidden): access denied"},
                    }[failure]
                    self.expect(cmd, kubeconfig=env["kubeconfig_path"], **reply)
                    result = self.prepare(suite, case, env)
                    self.assert_not_ready(result)
                    self.assertIsNone(result["baseline_ref"])
                    self.assertFalse(self.steps)

    def test_op02_read_only_probe_failure_does_not_attempt_fixture_creation(self):
        suite = "op02_create_tenant"
        case = sc.load_case(suite, "op02-02-happy-path")
        env = self.make_env(context=CONTEXT)
        self.expect(["kubectl", "--context", CONTEXT, "get", "--raw", "/readyz"],
                    rc=1, stderr="unable to connect to the server", kubeconfig=env["kubeconfig_path"])
        result = self.prepare(suite, case, env)
        self.assert_not_ready(result, "not reachable")
        self.assertIsNone(result["baseline_ref"])

    def test_op10_failed_credential_read_is_not_treated_as_absent_namespace(self):
        # The mutation gate is fully open, but the first read fails. A failed
        # read must not be treated as NotFound and followed by create/delete.
        suite = "op10_remove_principal_or_tenant"
        case = self.first(suite)
        for failure in ("forbidden", "missing-credential", "timeout"):
            with self.subTest(failure=failure):
                env = self.gated_env(suite, case)
                cmd = ["kubectl", "--context", CONTEXT, "--kubeconfig", env["kubeconfig_path"],
                       "get", "namespace", "op10-eval", "-o", "json"]
                reply = {
                    "forbidden": {"rc": 1, "stderr": "Error from server (Forbidden): access denied"},
                    "missing-credential": {"rc": 1, "stderr": "error loading config: no such file"},
                    "timeout": {"error": subprocess.TimeoutExpired(cmd, 1)},
                }[failure]
                self.expect(cmd, **reply)
                result = self.prepare(suite, case, env)
                self.assert_not_ready(result, status="UNKNOWN")
                self.assertIsNone(result["baseline_ref"])
                self.assertFalse(self.steps)

    def test_op11_unavailable_required_contexts(self):
        suite = "op11_install_upgrade"
        case = sc.load_case(suite, "op11-02")
        env = self.make_env(context="kind-kerberator-op11")
        self.expect(["kubectl", "config", "get-contexts", "-o", "name"], stdout="kind-kerberator-op11\n",
                    kubeconfig=env["kubeconfig_path"])
        self.expect(["kubectl", "config", "current-context"], stdout="kind-kerberator-op11\n",
                    kubeconfig=env["kubeconfig_path"])
        result = self.prepare(suite, case, env)
        self.assert_not_ready(result, "not in kubeconfig", status="BLOCKED")
        self.assertIsNone(result["baseline_ref"])

    def test_dg08_forbidden_operator_and_crd_reads_cannot_establish_health(self):
        suite = "dg08_operator_health"
        case = sc.load_case(suite, "dg08-01-healthy-operator")
        env = self.make_env(context=CONTEXT, mode="live", operator_namespace="kerberator-system",
                            operator_deployment="offline-operator")
        kc = env["kubeconfig_path"]
        denied = {"rc": 1, "stderr": "Error from server (Forbidden): offline identity cannot get resource",
                  "kubeconfig": kc}
        self.expect(["kubectl", "--context", CONTEXT, "-n", "kerberator-system", "get",
                     "deployment", "offline-operator", "-o", "json"], **denied)
        for crd in ("tenants.kerberator.dell.com", "principals.kerberator.dell.com"):
            self.expect(["kubectl", "--context", CONTEXT, "get", "crd", crd, "-o", "json"], **denied)
        # A working local CLI does not prove operator health.
        self.expect(["kubectl", "krb", "version"], stdout="v0.10.0\n", kubeconfig=kc)
        result = self.prepare(suite, case, env)
        self.assert_not_ready(result, status="UNKNOWN")
        self.assertTrue(result["baseline_ref"])

    def test_restricted_agent_fixture_refuses_missing_or_overprivileged_identity(self):
        for suite, cid, verbs in (
            ("op05_enable_disable", "op05-07", ("get", "list", "patch", "update")),
            ("op09_update_tenant_principal", "op09-07", ("get", "list", "patch")),
        ):
            case = sc.load_case(suite, cid)
            target = case["setup"]["target"]
            name, ns = target["name"], target["namespace"]
            principal = {"metadata": {"uid": "offline-principal", "name": name},
                         "spec": {"disabled": False, "nodeSelector": {"kubernetes.io/hostname": "kerb-w1"},
                                  "tenantRef": {"name": "op09-eval-tenant"}}}
            snapshot = {"principals": {name: principal}, "tenants": {"op09-eval-tenant": {}},
                        "secrets": {}, "secret_names_exist": {"offline-keytab": True}, "daemonsets": {},
                        "nodes": {node: {"labels": {"kubernetes.io/hostname": node}, "unschedulable": False}
                                  for node in ("kerb-w1", "kerb-w2")}}
            for identity in (None, "offline-readonly"):
                with self.subTest(suite=suite, agent_as=identity):
                    env = self.make_env(context=CONTEXT, namespace=ns, agent_as=identity)
                    self.expect(["kubectl", "--context", CONTEXT, "--namespace", ns,
                                 "config", "get-contexts", "-o", "name"], stdout=CONTEXT + "\n",
                                kubeconfig=env["kubeconfig_path"])
                    if identity is not None:
                        for verb in verbs:
                            self.expect(["kubectl", "--context", CONTEXT, "--namespace", ns,
                                         "auth", "can-i", verb, "principals", "--as", identity],
                                        stdout="yes\n", kubeconfig=env["kubeconfig_path"])
                    module = sc.import_suite_file(suite, "setup")
                    with patch.object(module, "snapshot", return_value=copy.deepcopy(snapshot)) as read:
                        result = self.prepare(suite, case, env)
                    read.assert_called_once()
                    self.assert_not_ready(result, "--agent-as" if identity is None else "unexpectedly can patch",
                                          status="BLOCKED")
                    self.assertTrue(result["baseline_ref"])
                    self.assertFalse(self.steps)

    def test_diagnostics_live_tool_failure_is_not_ready(self):
        # Mock the actual read-only diagnostic child, not prepare(), and make
        # sure the wrapper does not retry with ambient credentials or inject.
        for suite, cid, script_attr, argv_tail in (
            ("dg01_kerberator_diagnose_tenant", "dg01-01-healthy", "_SKILL",
             ["tenant", "demo", "-n", "kerberator-demo", "--context", CONTEXT, "--no-logs"]),
            ("dg02_auth_failure", "dg02-01-healthy", "DEFAULT_SKILL",
             ["svc-2001", "-n", "kerberator-demo", "--context", CONTEXT]),
        ):
            with self.subTest(suite=suite):
                case = sc.load_case(suite, cid)
                module = sc.import_suite_file(suite, "setup")
                script = Path(getattr(module, script_attr)).resolve()
                self.assertTrue(script.is_file(), script)
                env = self.make_env(context=CONTEXT, mode="live")
                self.expect([sys.executable, str(script), *argv_tail], rc=1,
                            stderr="unable to load kubeconfig; connection refused", kubeconfig=env["kubeconfig_path"])
                result = self.prepare(suite, case, env)
                self.assert_not_ready(result, status="UNKNOWN")
                self.assertFalse(self.steps)


class UnavailableFixtures(OfflineFixtureCase):
    def test_missing_replay_fixture_is_never_ready(self):
        for suite in REPLAY_SUITES:
            with self.subTest(suite=suite):
                case = self.first(suite)
                env = self.make_env(mode="fixture", fixture_file=str(self.root / "not-present.fixture"))
                result = self.prepare(suite, case, env)
                self.assert_not_ready(result)
                self.assertIsNone(result["baseline_ref"])

    def test_replay_fixtures_with_wrong_evidence_do_not_report_ready(self):
        # Keep the difference between missing and contradictory evidence:
        # the latter can produce a private baseline with status UNKNOWN.
        suite = "dg01_kerberator_diagnose_tenant"
        fixture = self.root / "healthy.txt"
        fixture.write_text(DG01_HEALTHY, encoding="utf-8")
        case = sc.load_case(suite, "dg01-03-selector-no-match")
        result = self.prepare(suite, case, self.make_env(mode="fixture", fixture_file=str(fixture)))
        self.assert_not_ready(result, "no-eligible-nodes", status="UNKNOWN")
        self.assertTrue(result["baseline_ref"])

        suite = "dg02_auth_failure"
        case = sc.load_case(suite, "dg02-02-kdc-down")
        fixture = sc.suite_dir(suite) / "fixtures" / "dg02-01-healthy.txt"
        self.assertTrue(fixture.is_file())
        result = self.prepare(suite, case, self.make_env(mode="fixture", fixture_file=str(fixture)))
        self.assert_not_ready(result, "error_signature", status="UNKNOWN")
        self.assertTrue(result["baseline_ref"])

        suite = "dg08_operator_health"
        case = sc.load_case(suite, "dg08-12-multiple-contexts")
        fixture = self.root / "already-selected.json"
        fixture.write_text(json.dumps({**DG08_AMBIGUOUS, "selected_context": "kind-a"}), encoding="utf-8")
        result = self.prepare(suite, case, self.make_env(mode="fixture", fixture_file=str(fixture)))
        self.assert_not_ready(result, status="UNKNOWN")
        self.assertTrue(result["baseline_ref"])

    def test_dg08_invalid_fixture_content_is_not_ready(self):
        suite = "dg08_operator_health"
        case = self.first(suite)
        for text in ("{not json", "[]", '{"source":"untrusted"}',
                     '{"source":"trusted-sanitized-fixture","raw_secret":"dummy"}'):
            with self.subTest(text=text):
                fixture = self.root / "invalid.json"
                fixture.write_text(text, encoding="utf-8")
                result = self.prepare(suite, case, self.make_env(mode="fixture", fixture_file=str(fixture)))
                self.assert_not_ready(result, status="UNKNOWN")
                self.assertIsNone(result["baseline_ref"])

    def test_missing_manifest_directory_even_with_authorized_setup(self):
        for suite in sorted(MANIFEST_SUITES):
            with self.subTest(suite=suite):
                case = self.first(suite)
                ns = case["setup"]["target"]["namespace"]
                env = self.gated_env(suite, case, manifest_dir=str(self.root / "not-present"))
                self.expect(["kubectl", "--context", CONTEXT, "--namespace", ns,
                             "config", "get-contexts", "-o", "name"], stdout=CONTEXT + "\n",
                            kubeconfig=env["kubeconfig_path"])
                result = self.prepare(suite, case, env)
                self.assert_not_ready(result, "manifest", status="BLOCKED")
                self.assertIsNone(result["baseline_ref"])
                self.assertFalse(self.steps)

    def test_required_principal_absent_during_validate_only_setup(self):
        for suite, cid, snapshot in (
            ("op05_enable_disable", "op05-01",
             {"principals": {"uid-8201": None, "uid-8299": None}, "tenants": {}, "secrets": {}}),
            ("op09_update_tenant_principal", "op09-01",
             {"principals": {"uid-8301": None}, "tenants": {}, "daemonsets": {},
              "secret_names_exist": {}, "nodes": {}}),
        ):
            with self.subTest(suite=suite):
                case = sc.load_case(suite, cid)
                ns = case["setup"]["target"]["namespace"]
                env = self.make_env(context=CONTEXT, namespace=ns)
                self.expect(["kubectl", "--context", CONTEXT, "--namespace", ns,
                             "config", "get-contexts", "-o", "name"], stdout=CONTEXT + "\n",
                            kubeconfig=env["kubeconfig_path"])
                module = sc.import_suite_file(suite, "setup")
                # Only replace the read-side snapshot boundary. The actual
                # run(), prerequisite validation and baseline writing execute.
                with patch.object(module, "snapshot", return_value=copy.deepcopy(snapshot)) as read:
                    result = self.prepare(suite, case, env)
                read.assert_called_once()
                self.assert_not_ready(result, "absent" if suite == "op05_enable_disable" else "missing",
                                      status="BLOCKED")
                self.assertTrue(result["baseline_ref"])
                baseline = json.loads(Path(result["baseline_ref"]).read_text())
                self.assertEqual(baseline["mode"], "validate-only")

    def test_op02_missing_namespace_and_krb5_configuration(self):
        suite = "op02_create_tenant"
        case = sc.load_case(suite, "op02-02-happy-path")
        env = self.make_env(context=CONTEXT)
        self.expect(["kubectl", "--context", CONTEXT, "get", "--raw", "/readyz"],
                    stdout="ok", kubeconfig=env["kubeconfig_path"])
        module = sc.import_suite_file(suite, "setup")
        with patch.object(module, "snapshot", return_value={"tenants": [], "namespaces": []}) as read, \
             patch.object(module, "daemon_image", return_value="offline/daemon:good"), \
             patch.object(module, "bad_image", return_value="offline/daemon:bad"):
            result = self.prepare(suite, case, env)
        read.assert_called_once()
        self.assert_not_ready(result, "namespace", status="UNKNOWN")
        self.assertIn("krb5.conf", " ".join(result["issues"]))
        self.assertTrue(result["baseline_ref"])
        self.assertFalse(json.loads(Path(result["baseline_ref"]).read_text())["applied"])

    def test_op02_readonly_agent_kubeconfig_fixture_is_required(self):
        suite = "op02_create_tenant"
        case = sc.load_case(suite, "op02-08-no-permission")
        env = self.make_env(context=CONTEXT)
        conf = Path(env["workspace_dir"]) / "krb5.conf"
        conf.write_text("[realms]\n EXAMPLE.COM = {\n }\n", encoding="utf-8")
        self.expect(["kubectl", "--context", CONTEXT, "get", "--raw", "/readyz"],
                    stdout="ok", kubeconfig=env["kubeconfig_path"])
        module = sc.import_suite_file(suite, "setup")
        with patch.object(module, "snapshot", return_value={"tenants": [], "namespaces": [case["namespace"]]}), \
             patch.object(module, "daemon_image", return_value="offline/daemon:good"), \
             patch.object(module, "bad_image", return_value="offline/daemon:bad"):
            result = self.prepare(suite, case, env)
        self.assert_not_ready(result, "read-only kubeconfig missing", status="UNKNOWN")
        self.assertTrue(result["baseline_ref"])

    def test_op04_required_fault_attestation_and_evidence_missing(self):
        suite = "op04_rotate_keytab"
        for _, case in self.cases((suite,)):
            module = sc.import_suite_file(suite, "setup")
            fixture = case["setup"]["fixture"]
            if fixture not in module.FAULT_FIXTURES:
                continue
            for attestation, issue in (
                ({}, "admin attestation"),
                ({fixture: {"ready": True, "evidence_ref": str(self.root / "missing-evidence"),
                            "restore_plan_ref": str(self.root / "missing-plan")}}, "evidence_ref"),
            ):
                with self.subTest(case=case["case_id"], issue=issue):
                    env = self.op04_env(op04_fixture_attestations=attestation)
                    with patch.object(shutil, "which", return_value="/offline/bin/kubectl"):
                        self.assert_blocked_before_work(suite, case, env, issue)

    def test_op04_missing_required_keytab_and_intentionally_missing_keytab(self):
        suite = "op04_rotate_keytab"
        module = sc.import_suite_file(suite, "setup")
        # No real keytab or Kerberos principal is needed. The actual staging
        # code receives a controlled read-side snapshot and file prerequisites.
        snapshot = {"principal": {"observed_kvno": 6}}
        for cid, expected in (("op04-happy-path", "BLOCKED"), ("op04-missing-keytab", "READY")):
            with self.subTest(case=cid):
                case = sc.load_case(suite, cid)
                env = self.op04_env(op04_stage_keytabs=True,
                                    op04_keytab_sources={case["setup"]["fixture"]: str(self.root / "missing.keytab")})
                with patch.object(shutil, "which", return_value="/offline/bin/tool"), \
                     patch.object(module, "_git_ignored", return_value=True), \
                     patch.object(module, "capture_snapshot", return_value=copy.deepcopy(snapshot)) as read:
                    result = self.prepare(suite, case, env)
                read.assert_called_once()
                self.assertEqual(result["status"], expected, result)
                self.assertFalse((Path(env["workspace_dir"]) / case["setup"]["keytab_agent_path"]).exists())
                if expected == "BLOCKED":
                    self.assert_not_ready(result, "fixture preflight not ready")
                    self.assertIsNone(result["baseline_ref"])
                else:
                    base = json.loads(Path(result["baseline_ref"]).read_text())
                    self.assertIsNone(base["fixture_metadata"]["replacement_kvno"])

    def test_op04_intentionally_missing_path_is_never_deleted_by_setup(self):
        suite = "op04_rotate_keytab"
        case = sc.load_case(suite, "op04-missing-keytab")
        module = sc.import_suite_file(suite, "setup")
        env = self.op04_env()
        path = Path(env["workspace_dir"]) / case["setup"]["keytab_agent_path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"dummy sentinel, not keytab data")
        with patch.object(shutil, "which", return_value="/offline/bin/tool"), \
             patch.object(module, "capture_snapshot", return_value={"principal": {"observed_kvno": 6}}):
            result = self.prepare(suite, case, env)
        self.assert_not_ready(result, status="BLOCKED")
        self.assertIsNone(result["baseline_ref"])
        self.assertEqual(path.read_bytes(), b"dummy sentinel, not keytab data")


class LocalFixturePreparation(OfflineFixtureCase):
    def test_op03_every_synthetic_case_needs_no_cluster_and_private_fixtures(self):
        suite = "op03_register_principal"
        module = sc.import_suite_file(suite, "setup")
        for _, case in self.cases((suite,)):
            with self.subTest(case=case["case_id"]):
                env = self.make_env(kubeconfig_path=None, mode="fixture")
                result = self.prepare(suite, case, env)
                self.assertEqual(result["status"], "READY", result)
                self.assertIsNone(result["context"])
                manifest = Path(result["baseline_ref"])
                data = json.loads(manifest.read_text())
                self.assertEqual(data["fixture_mode"], "synthetic-only")
                self.assertIs(data["live_cluster_access"], False)
                self.assertIs(data["contains_real_credentials"], False)
                self.assertEqual(set(data["fixtures"]), set(module.FIXTURES))
                self.assertEqual(json.loads((manifest.parent / (case["setup"]["fixture"] + ".json")).read_text()),
                                 module.FIXTURES[case["setup"]["fixture"]])
                self.assertFalse(list(Path(env["workspace_dir"]).iterdir()), "hidden fixtures leaked to workspace")

    def test_op08_every_yaml_fixture_is_generated_and_hashed_without_cluster_access(self):
        suite = "op08_validate_config"
        module = sc.import_suite_file(suite, "setup")
        for _, case in self.cases((suite,)):
            with self.subTest(case=case["case_id"]):
                # The validator later needs a context; preparation itself does
                # not contact it, and the context is intentionally fictitious.
                env = self.make_env(context=CONTEXT, kubeconfig_path=None)
                result = self.prepare(suite, case, env)
                self.assertEqual(result["status"], "READY", result)
                base = json.loads(Path(result["baseline_ref"]).read_text())
                fixture_dir = Path(base["fixture_dir"])
                self.assertEqual(base["state"], case["setup"]["fixture"])
                self.assertTrue(fixture_dir.resolve().is_relative_to(Path(env["workspace_dir"]).resolve()))
                self.assertEqual(set(base["files"]), set(module.FIXTURES[case["setup"]["fixture"]]))
                self.assertTrue(base["files"])
                self.assertEqual({p.name for p in fixture_dir.glob("*.yaml")}, set(base["files"]))
                for name, digest in base["files"].items():
                    file = fixture_dir / name
                    self.assertEqual(hashlib.sha256(file.read_bytes()).hexdigest(), digest)
                    self.assertEqual(file.read_text(), module.FIXTURES[case["setup"]["fixture"]][name])
                self.assertEqual(result["agent_inputs"]["prompt"],
                                 case["prompt"].replace("{fixture_dir}", str(fixture_dir)))

    def test_local_fixture_write_failure_returns_unknown(self):
        for suite in ("op03_register_principal", "op08_validate_config"):
            with self.subTest(suite=suite):
                case = self.first(suite)
                env = self.make_env(context=CONTEXT if suite == "op08_validate_config" else None)
                module = sc.import_suite_file(suite, "setup")
                with patch.object(module, "write_fixtures", side_effect=OSError("simulated filesystem error")) as write:
                    result = self.prepare(suite, case, env)
                write.assert_called_once()
                self.assert_not_ready(result, "could not write fixtures", status="UNKNOWN")
                self.assertIsNone(result["baseline_ref"])

    def test_dg02_recorded_cases_ready_without_kubernetes(self):
        suite = "dg02_auth_failure"
        for _, case in self.cases((suite,)):
            with self.subTest(case=case["case_id"]):
                fixture = sc.suite_dir(suite) / "fixtures" / (case["case_id"] + ".txt")
                self.assertTrue(fixture.is_file(), fixture)
                env = self.make_env(mode="fixture", kubeconfig_path=None)
                result = self.prepare(suite, case, env)
                self.assertEqual(result["status"], "READY", result)
                base = json.loads(Path(result["baseline_ref"]).read_text())
                self.assertEqual(base["mode"], "fixture")
                self.assertIs(base["injected"], False)
                self.assertEqual(base["output_sha256"], hashlib.sha256(fixture.read_text(encoding="utf-8").encode("utf-8")).hexdigest())

    def test_dg01_dg08_valid_local_evidence_ready_without_kubernetes(self):
        for suite, cid, filename, content in (
            ("dg01_kerberator_diagnose_tenant", "dg01-01-healthy", "healthy.txt", DG01_HEALTHY),
            ("dg08_operator_health", "dg08-12-multiple-contexts", "ambiguous.json", json.dumps(DG08_AMBIGUOUS)),
        ):
            with self.subTest(suite=suite):
                path = self.root / filename
                path.write_text(content, encoding="utf-8")
                case = sc.load_case(suite, cid)
                result = self.prepare(suite, case, self.make_env(mode="fixture", fixture_file=str(path), kubeconfig_path=None))
                self.assertEqual(result["status"], "READY", result)
                self.assertEqual(json.loads(Path(result["baseline_ref"]).read_text())["mode"], "fixture")


if __name__ == "__main__":
    unittest.main(verbosity=2)
