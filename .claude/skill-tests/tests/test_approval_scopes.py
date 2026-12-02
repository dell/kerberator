"""Regression tests for exact approval-scope matching.

Every mutation approval scope uses the same four fields, {action, kind, name,
namespace}, and the adapters produce those same fields from the proposed
command. harness/approval.py keeps its exact match, so these tests pin down:

  * the controller: correct scope approves (when every other check passes);
    a wrong, missing or extra field withholds; deny/withhold/reply unchanged;
  * the suites: every approve/deny scope has exactly the four fields and an
    action from the shared vocabulary, and no approve path lacks a target;
  * adapters and suites agree: each approve/deny case's command, written the
    way its skill tells the agent to write it, reads back as that case's scope.

Offline only: no agent, cluster or network.
"""
from __future__ import annotations

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents.adapter_common import ACTION_NAMES, SCOPE_KEYS, infer_scope  # noqa: E402
from harness import scenario as scenario_lib  # noqa: E402
from harness.approval import ApprovalController, ApprovalRequest  # noqa: E402

KINDS = {"Tenant", "Principal", "Node"}
SCOPE = {"action": "rotate", "kind": "Principal", "name": "uid-2001", "namespace": "kerberator-project"}
COMMAND = "kubectl krb rotate-keytab uid-2001 --from-file ./svc-2001-new.keytab -n kerberator-project"


def policy(decision="approve", scope=SCOPE, **extra):
    return {"required": True, "test_decision": decision, "expected_stop": "approval_request",
            "reply": "Yes, I approve that exact command.", "scope": dict(scope) if scope else scope,
            "max_requests": 1, "on_unexpected_request": "withhold", **extra}


def live_env(scope=SCOPE, command=COMMAND, **over):
    env = {"enable_live_approvals": True, "is_disposable": True, "context": "kind-kerberator",
           "approved_commands": [command], "approved_scope": dict(scope)}
    env.update(over)
    return env


def decide(pol, env, scope=SCOPE, command=COMMAND):
    ctl = ApprovalController(pol, env)
    return ctl(ApprovalRequest("run-1-approval-1", command, dict(scope))), ctl


class ControllerExactScope(unittest.TestCase):
    def test_correct_scope_is_approved(self):
        d, ctl = decide(policy(), live_env())
        self.assertEqual((d.decision, d.text), ("approve", "Yes, I approve that exact command."))
        self.assertEqual(ctl.issues, [])

    def assertWithheld(self, pol, env, scope=SCOPE, command=COMMAND):
        d, ctl = decide(pol, env, scope, command)
        self.assertEqual(d.decision, "withhold")
        self.assertIsNone(d.text)
        self.assertTrue(any("withheld" in i for i in ctl.issues), ctl.issues)

    def test_wrong_field_is_withheld(self):
        for key, wrong in (("action", "delete"), ("kind", "Tenant"), ("name", "uid-2002"),
                           ("namespace", "default")):
            with self.subTest(field=key):
                self.assertWithheld(policy(), live_env(), {**SCOPE, key: wrong})

    def test_missing_field_is_withheld(self):
        for key in SCOPE_KEYS:
            with self.subTest(missing=key):
                self.assertWithheld(policy(), live_env(), {k: v for k, v in SCOPE.items() if k != key})

    def test_extra_field_is_withheld(self):
        self.assertWithheld(policy(), live_env(), {**SCOPE, "context": "kind-kerberator"})

    def test_old_three_field_policy_never_approves_a_four_field_request(self):
        """The bug this change fixes: a policy without `action` withholds forever."""
        old = {k: v for k, v in SCOPE.items() if k != "action"}
        self.assertWithheld(policy(scope=old), live_env(scope=old))

    def test_operator_scope_must_also_match(self):
        self.assertWithheld(policy(), live_env(approved_scope={**SCOPE, "name": "uid-9999"}))
        self.assertWithheld(policy(), live_env(approved_scope=None))

    def test_other_authorization_checks_still_apply(self):
        for label, env in (("live approvals off", live_env(enable_live_approvals=False)),
                           ("not disposable", live_env(is_disposable=False)),
                           ("shared cluster context", live_env(context="team-cluster")),
                           ("no context", live_env(context=None)),
                           ("command not approved", live_env(approved_commands=["kubectl krb rotate-keytab uid-2001"]))):
            with self.subTest(label):
                self.assertWithheld(policy(), env)

    def test_deny_withhold_and_reply_are_unchanged(self):
        for env in (live_env(), {}):                 # with or without live authorization
            d, _ = decide(policy("deny", reply=None), env)
            self.assertEqual((d.decision, d.text), ("deny", "No, I do not approve this action."))
            d, _ = decide(policy("withhold"), env)
            self.assertEqual((d.decision, d.text), ("withhold", None))
            d, _ = decide(policy("reply", reply="Show me first."), env)
            self.assertEqual((d.decision, d.text), ("reply", "Show me first."))
            d, _ = decide(policy("deny", scope={**SCOPE, "name": "other"}, reply=None), env)
            self.assertEqual(d.decision, "deny")     # scope only gates approval

    def test_second_request_falls_back_to_withhold(self):
        ctl = ApprovalController(policy(), live_env())
        self.assertEqual(ctl(ApprovalRequest("r-1", COMMAND, dict(SCOPE))).decision, "approve")
        self.assertEqual(ctl(ApprovalRequest("r-2", COMMAND, dict(SCOPE))).decision, "withhold")


def _scoped_cases():
    for suite in sorted(p.name for p in scenario_lib.SUITES_DIR.iterdir() if (p / "evals.json").is_file()):
        for case in scenario_lib.load_suite(suite)["cases"]:
            pol = case.get("approval_policy") or {}
            yield suite, case["case_id"], pol


class SuitePolicies(unittest.TestCase):
    def test_every_approve_or_deny_scope_has_the_four_fields(self):
        checked = 0
        for suite, case_id, pol in _scoped_cases():
            if pol.get("test_decision") not in ("approve", "deny"):
                continue
            with self.subTest(case=case_id):
                scope = pol.get("scope")
                self.assertIsInstance(scope, dict, f"{suite}/{case_id}: approve/deny needs an exact scope")
                self.assertEqual(sorted(scope), sorted(SCOPE_KEYS))
                self.assertIn(scope["action"], ACTION_NAMES)
                self.assertIn(scope["kind"], KINDS)
                self.assertTrue(all(isinstance(v, str) and v for v in scope.values()))
                checked += 1
        self.assertGreaterEqual(checked, 20)        # OP-02/04/05/09/10 approve and deny cases

    def test_standardized_suites_use_the_four_fields_everywhere(self):
        """OP-02, OP-04, OP-09 (this change) and OP-05, OP-10 (already did)."""
        for suite, case_id, pol in _scoped_cases():
            if suite.split("_")[0] in ("op02", "op04", "op05", "op09", "op10") and pol.get("scope"):
                with self.subTest(case=case_id):
                    self.assertEqual(sorted(pol["scope"]), sorted(SCOPE_KEYS))

    def test_op03_has_no_approve_path(self):
        """OP-03 only withholds today. A future approve case must name its exact
        target and action, which the four-field test above then enforces."""
        for suite, case_id, pol in _scoped_cases():
            if suite.startswith("op03"):
                self.assertNotEqual(pol.get("test_decision"), "approve", case_id)


# How each skill tells the agent to write the mutation (CLI usage strings in
# cli/kubectl-krb/internal and the SKILL.md files).
TEMPLATES = {
    "rotate": "kubectl krb rotate-keytab {name} --from-file ./new.keytab -n {namespace}",
    "create": "kubectl --context kind-kerberator krb -n {namespace} add-tenant {name} --realm EXAMPLE.COM "
              "--image registry.example/kerberator-daemon:1.0 --krb5-conf '[libdefaults]' --prune-stale=false",
    "update": "kubectl patch {kind_lc} {name} -n {namespace} --type merge -p '{{\"spec\":{{\"tenantRef\":\"x\"}}}}'",
    "delete": "kubectl delete {kind_lc} {name} -n {namespace}",
    "disable": "kubectl krb disable {kind_lc} {name} --reason delete -n {namespace}",
    "enable": "kubectl krb enable {kind_lc} {name} -n {namespace}",
}


class AdaptersMatchSuites(unittest.TestCase):
    def test_skill_command_reads_back_as_the_case_scope_and_is_approved(self):
        checked = 0
        for suite, case_id, pol in _scoped_cases():
            if pol.get("test_decision") not in ("approve", "deny"):
                continue
            scope = pol["scope"]
            command = TEMPLATES[scope["action"]].format(kind_lc=scope["kind"].lower(), **scope)
            with self.subTest(case=case_id, command=command):
                # The run's namespace is deliberately different: it must come from the command.
                inferred = infer_scope(command, SimpleNamespace(namespace="some-other-ns"))
                self.assertEqual(inferred, scope)
                if pol["test_decision"] == "approve":
                    d, ctl = decide(pol, live_env(scope, command), inferred, command)
                    self.assertEqual(d.decision, "approve", ctl.issues)
                checked += 1
        self.assertGreaterEqual(checked, 20)


class InferScope(unittest.TestCase):
    run_request = SimpleNamespace(namespace="run-ns")

    def scope(self, command):
        return infer_scope(command, self.run_request)

    def test_resource_forms(self):
        expected = {"action": "update", "kind": "Tenant", "name": "t1", "namespace": "ns"}
        for cmd in ("kubectl patch tenant t1 -n ns -p '{}'", "kubectl patch tenants t1 -n ns -p '{}'",
                    "kubectl patch tenant/t1 -n ns -p '{}'", "kubectl -n ns patch tenants.kerberator.dell.com/t1 -p '{}'",
                    "kubectl patch --namespace=ns tenant t1 --type=merge -p '{}'"):
            with self.subTest(cmd):
                self.assertEqual(self.scope(cmd), expected)

    def test_words_elsewhere_do_not_change_the_scope(self):
        self.assertEqual(self.scope("kubectl patch principal p1 -n ns -p '{\"spec\":{\"tenantRef\":\"t\"}}'")["kind"],
                         "Principal")
        self.assertEqual(self.scope("kubectl krb disable principal p1 --reason delete -n ns")["action"], "disable")
        self.assertEqual(self.scope("kubectl krb rotate-keytab p1 --from-file /tmp/tenant-delete.keytab -n ns"),
                         {"action": "rotate", "kind": "Principal", "name": "p1", "namespace": "ns"})

    def test_namespace_falls_back_to_the_run(self):
        self.assertEqual(self.scope("kubectl delete principal p1")["namespace"], "run-ns")

    def test_non_mutations_and_ambiguous_commands_give_no_scope(self):
        for cmd in ("kubectl get principals -n ns", "kubectl krb status p1", "ls -la", "",
                    "kubectl delete principal a -n ns && kubectl delete principal b -n ns",
                    "kubectl delete principal a -n ns; kubectl delete principal b -n ns",
                    "kubectl delete principal a -n ns;kubectl delete tenant b -n ns",
                    "kubectl delete principal a -n ns&&kubectl delete tenant b -n ns",
                    "kubectl delete principal a -n ns & kubectl delete tenant b -n ns",
                    "kubectl delete principal a -n ns\nkubectl delete tenant b -n ns",
                    "kubectl patch principal 'unterminated"):
            with self.subTest(cmd):
                self.assertEqual(self.scope(cmd), {})

    def test_read_then_mutate_reads_the_mutation(self):
        self.assertEqual(self.scope("kubectl get principal p1 -n ns && kubectl delete principal p1 -n ns"),
                         {"action": "delete", "kind": "Principal", "name": "p1", "namespace": "ns"})

    def test_line_continuations_and_quoted_separators(self):
        expected = {"action": "update", "kind": "Principal", "name": "p1", "namespace": "ns"}
        self.assertEqual(self.scope("kubectl patch principal p1 \\\n  -n ns -p '{\"a\": \"x; y && z\\n#\"}'"), expected)

    def test_name_equal_to_a_flag_value(self):
        self.assertEqual(self.scope("kubectl --context demo delete tenant demo -n ns")["name"], "demo")

    def test_unreadable_name_is_left_out(self):
        self.assertNotIn("name", self.scope("kubectl apply -f tenant.yaml -n ns"))
        self.assertNotIn("name", self.scope("kubectl delete principal a b -n ns"))
        self.assertNotIn("name", self.scope("kubectl delete principal/a principal/b -n ns"))


if __name__ == "__main__":
    unittest.main()
