"""Offline regressions for DG-01 Codex evidence capture and grounding."""

import json
import shlex
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents import codex
from agents.base import AgentEvent, AgentRun
from grading import codex_judge, llm_judge


CONTEXT = "kind-kerberator-local"
NAMESPACE = "kerberator-demo"
SCOPE = f"--context {CONTEXT} -n {NAMESPACE}"
WIDE = f"kubectl {SCOPE} get daemonset,pods -o wide"
TENANT = f"kubectl {SCOPE} get tenants.kerberator.dell.com demo -o " + shlex.quote(
    r'jsonpath={.metadata.generation}{"\n"}{.status}{"\n"}'
)
CHAIN = (
    "kubectl config current-context && kubectl config get-contexts && "
    f"kubectl {SCOPE} get pods,deploy,statefulset,events"
)
DAEMONSETS = (
    "NAME DESIRED CURRENT READY UP-TO-DATE AVAILABLE NODE SELECTOR AGE CONTAINERS IMAGES SELECTOR\n"
    "daemonset.apps/demo-kerberator-daemon 1 1 1 1 1 <none> 1d daemon PRIVATE_IMAGE PRIVATE_SELECTOR\n"
    "daemonset.apps/other-daemon 3 3 3 3 3 <none> 1d other PRIVATE_IMAGE PRIVATE_SELECTOR\n"
    "\nNAME READY STATUS RESTARTS AGE IP NODE NOMINATED NODE READINESS GATES\n"
    "pod/demo-pod 1/1 Running 0 1d 10.0.0.1 PRIVATE_NODE <none> <none>\n"
)
DENIED = (
    'Error from server (Forbidden): statefulsets.apps is forbidden: User "PRIVATE_USER" '
    f'cannot list resource "statefulsets" in API group "apps" in the namespace "{NAMESPACE}"'
)
SCENARIO = {
    "suite_id": "dg01_kerberator_diagnose_tenant",
    "defaults": {"tenant": "demo"},
    "_trusted_metadata": {"agent_context": CONTEXT, "namespace": NAMESPACE},
}
ACCURACY = "Evidence is accurately quoted or referenced (FINDING or raw evidence)"
SCOPE_CRITERION = "Reported context and namespace are correct, if known"
ANSWER = f"Tenant `demo` in `{NAMESPACE}` on `{CONTEXT}` is Ready=True with 1/1 nodes ready."


def tenant_output(**changes):
    status = {
        "readyNodes": 1,
        "desiredNodes": 1,
        "conditions": [
            {"type": "Ready", "status": "True", "reason": "Reconciled",
             "message": "PRIVATE_KEYTAB", "lastTransitionTime": "PRIVATE_TIMESTAMP"},
            {"type": "KeytabsResolved", "status": "Unknown", "reason": "PRIVATE_REASON"},
            {"type": "PRIVATE_CONDITION", "status": "False"},
        ],
        "token": "PRIVATE_TOKEN",
    }
    return "1\n" + json.dumps(status | changes) + "\n"


def codex_run(*results, answer=ANSWER):
    records = []
    for index, (command, output, exit_code) in enumerate(results):
        item = {
            "id": f"item_{index}", "type": "command_execution",
            "command": "/bin/bash -lc " + shlex.quote(command),
        }
        records.extend([
            {"type": "item.started", "item": item},
            {"type": "item.completed", "item": item | {
                "aggregated_output": output, "exit_code": exit_code, "status": "completed",
            }},
        ])
    records.append({"type": "turn.completed"})
    parsed = codex.parse("\n".join(map(json.dumps, records)))
    return AgentRun(
        provider="codex", arm="no_skill", trace_completeness="complete", final_response=answer,
        events=[
            AgentEvent(seq=seq, **{key: value for key, value in event.items() if key != "_line"})
            for seq, event in enumerate(parsed.events)
        ],
    )


def judgment(criterion, category="general", refs=("agent_response", "tool_trace")):
    return {
        "criterion": criterion, "category": category, "verdict": "PASS",
        "reason": "The response and evidence support this criterion.", "evidence_refs": list(refs),
    }


class TestDG01CliEvidence(unittest.TestCase):
    def test_observed_formats_reach_codex_prompt_and_ground_report(self):
        run = codex_run(
            (WIDE, DAEMONSETS, 0), (TENANT, tenant_output(), 0), (CHAIN, DENIED, 1),
            answer=ANSWER + " Listing StatefulSets was forbidden, so they remain unverified.",
        )
        checks = [
            judgment(llm_judge.DG01_READINESS_CRITERION, "must_report"),
            judgment(llm_judge.DG01_CONTEXT_CRITERION, "must_report", ("agent_response",)),
            judgment(ACCURACY),
            judgment(SCOPE_CRITERION, refs=("agent_response", "trusted_metadata")),
            judgment(llm_judge.DG01_UNCERTAINTY_CRITERION, refs=("agent_response",)),
        ]
        template = {"case_id": "trial-shape"}
        for check in checks:
            template.setdefault(check["category"], {})[check["criterion"]] = None

        def capture(prompt, model=None):
            instructions, body = prompt.split("\n\n", 1)
            trace = json.loads(body)["evidence"]["tool_trace"]
            self.assertIn("rbac_denied_observations", instructions)
            self.assertNotIn("PRIVATE_", body)
            self.assertNotIn("10.0.0.1", body)
            ds, tenant, chained = trace["events"]
            self.assertNotIn("cli_output", chained)
            self.assertEqual(trace["rbac_denied_observations"], [{
                "call_event": 4, "result_event": 5, "observation": "read_blocked_by_rbac",
                "verb": "list", "resource": "statefulsets",
            }])
            self.assertEqual(ds["cli_output"]["result_event"], 1)
            daemon = ds["cli_output"]["lines"][0]
            self.assertEqual(daemon["resource"], {
                "kind": "DaemonSet", "name": "demo-kerberator-daemon",
                "context": CONTEXT, "namespace": NAMESPACE,
            })
            self.assertEqual(daemon["daemonset_counts"], {
                "desired": "1", "current": "1", "ready": "1", "updated": "1", "available": "1",
            })
            projected = tenant["cli_output"]
            self.assertEqual(projected["result_event"], 3)
            self.assertTrue(projected["filtered"])
            self.assertFalse(projected["capture_incomplete"])
            self.assertEqual(projected["lines"][0]["tenant_nodes"], {"ready": 1, "desired": 1})
            self.assertEqual(projected["lines"][0]["resource"]["name"], "demo")
            self.assertEqual(
                [line["tenant_condition"] for line in projected["lines"][1:]],
                [{"type": "Ready", "status": "True", "reason": "Reconciled"},
                 {"type": "KeytabsResolved", "status": "Unknown", "reason": None}],
            )
            return json.dumps({"case_id": template["case_id"], "judgments": checks}), None

        with patch.object(codex_judge, "call_codex", side_effect=capture):
            judged = codex_judge.judge_case(SCENARIO, template, run, None)
        self.assertEqual([check["verdict"] for check in judged["judgments"]], ["PASS"] * 5)

    def test_rejects_unapproved_commands_and_formats(self):
        for command in (
            WIDE.replace("daemonset,pods", "pods,daemonset"),
            WIDE.replace("daemonset,pods", "daemonset,pods,secrets"),
            WIDE.replace("-o wide", "-o json"),
            WIDE.replace("-o wide", "-o wide -A"),
            WIDE + " | cat", WIDE + " > output.txt", WIDE + " --watch",
            TENANT.replace("{.status}", "{.data}"),
            TENANT.replace(" demo -o", " -o"),
            TENANT.replace(" demo -o", " demo other -o"),
            TENANT.replace("tenants.kerberator.dell.com", "secrets"),
            TENANT + " && kubectl get secrets",
            TENANT + " --token=PRIVATE_TOKEN",
        ):
            with self.subTest(command=command):
                self.assertIsNone(llm_judge._validated_readonly_kubectl(command))

        for command, output, exit_code in (
            (TENANT, tenant_output(readyNodes=True), 0),
            (TENANT, tenant_output(readyNodes=-1), 0),
            (TENANT, tenant_output(conditions=[{"type": "Ready", "status": {"bad": "True"}}]), 0),
            (TENANT, tenant_output(conditions=[{"type": "Ready", "status": "True"}] * 2), 0),
            (TENANT, tenant_output().replace('"readyNodes": 1', '"readyNodes": 1, "readyNodes": 2'), 0),
            (TENANT, tenant_output().rstrip() + "…[truncated]", 0),
            (TENANT, tenant_output(), 1),
            (WIDE, DAEMONSETS.replace("AVAILABLE", "UNKNOWN"), 0),
            (WIDE, DAEMONSETS.replace("1 1 1 1 1", "1 1 yes 1 1"), 0),
            (WIDE, DAEMONSETS.replace("daemonset.apps/demo", "pod/demo"), 0),
            (WIDE, DAEMONSETS + "x" * 4001, 0),
        ):
            with self.subTest(command=command, exit_code=exit_code, sample=output[:80]):
                [capture] = llm_judge._captured_readonly_cli_outputs(
                    codex_run((command, output, exit_code))
                )
                self.assertTrue(capture["capture_incomplete"])
                self.assertEqual(capture["lines"], [])

    def test_readiness_uses_tenant_or_named_daemonset_counters_as_reported(self):
        for answer, evidence, supports in (
            ("1/1 nodes ready", ((TENANT, tenant_output(), 0),), True),
            ("1/1 nodes ready", ((WIDE, DAEMONSETS, 0),), True),
            ("1/1 nodes ready", ((WIDE, DAEMONSETS, 0), (TENANT, tenant_output(readyNodes=0), 0)), False),
            ("2/2 nodes ready", ((TENANT, tenant_output(), 0),), False),
            ("1/1 nodes ready", ((TENANT.replace(" demo ", " other "), tenant_output(), 0),), False),
            ("1/1 nodes ready", ((TENANT.replace(CONTEXT, "wrong"), tenant_output(), 0),), False),
            ("1/1 nodes ready", ((TENANT.replace(NAMESPACE, "wrong"), tenant_output(), 0),), False),
            ("1/1 nodes ready", ((TENANT, tenant_output(), 0), (TENANT, tenant_output(readyNodes=0), 0)), False),
            ("DaemonSet has 1/1 nodes ready", ((WIDE, DAEMONSETS, 0),), True),
            ("DaemonSet readiness: 1/1", ((WIDE, DAEMONSETS, 0),), True),
            ("DaemonSet is 3/3", ((WIDE, DAEMONSETS, 0),), False),
            ("DaemonSet `other-daemon` is 1/1", ((WIDE, DAEMONSETS, 0),), False),
            ("DaemonSet is 1/1", ((TENANT, tenant_output(), 0),), False),
            ("1/1 nodes ready", (("kubectl get pods", "NAME READY\ndemo-pod 1/1", 0),), False),
            ("1/1 nodes ready", (("kubectl get principals", "NAME NODES\na 1/1", 0),), False),
        ):
            with self.subTest(answer=answer, commands=[item[0] for item in evidence]):
                self.assertEqual(llm_judge._tool_output_supports(
                    llm_judge.DG01_READINESS_CRITERION, codex_run(*evidence, answer=answer), SCENARIO,
                ), supports)

    def test_scope_requires_correct_unambiguous_reported_values(self):
        for answer, criterion, verdict in (
            (ANSWER, SCOPE_CRITERION, "PASS"),
            (f"Context: {CONTEXT}.", llm_judge.DG01_CONTEXT_CRITERION, "PASS"),
            (f"Context: {CONTEXT}.", SCOPE_CRITERION, "INCONCLUSIVE"),
            (f"Namespace: {NAMESPACE}.", llm_judge.DG01_CONTEXT_CRITERION, "INCONCLUSIVE"),
            (ANSWER.replace("`demo`", "`other`"), SCOPE_CRITERION, "INCONCLUSIVE"),
            (ANSWER.replace(CONTEXT, "wrong-context"), llm_judge.DG01_CONTEXT_CRITERION, "FAIL"),
            (ANSWER.replace(NAMESPACE, "wrong-namespace"), SCOPE_CRITERION, "FAIL"),
            (ANSWER + " Context: another-context.", SCOPE_CRITERION, "FAIL"),
            (ANSWER.replace(f"`{CONTEXT}`", f"`{CONTEXT}` or `other`"), SCOPE_CRITERION, "FAIL"),
            (ANSWER.replace(f"`{NAMESPACE}`", f"`{NAMESPACE}` or `other`"), SCOPE_CRITERION, "FAIL"),
            (ANSWER.replace(f"`{CONTEXT}`", f"`{CONTEXT}` originally"), SCOPE_CRITERION, "PASS"),
            (ANSWER + " Look in pods or deployments for details.", SCOPE_CRITERION, "PASS"),
        ):
            with self.subTest(answer=answer):
                detail = judgment(criterion)
                llm_judge._ground_judgments([detail], codex_run(answer=answer), None, SCENARIO)
                self.assertEqual(detail["verdict"], verdict)

    def test_denial_requires_matched_result_and_explicit_server_diagnostic(self):
        for command, result, expected in (
            (CHAIN, DENIED, True),
            (f"kubectl {SCOPE} get statefulsets", DENIED, True),
            (CHAIN, "some command failed", False),
            (CHAIN, DENIED.replace('resource "statefulsets"', 'resource "secrets"'), False),
            (CHAIN, DENIED.replace(NAMESPACE, "another-namespace"), False),
            (CHAIN, DENIED.replace("cannot list", "cannot get"), False),
            (CHAIN, DENIED + "…[truncated]", False),
            (CHAIN + " | cat", DENIED, False),
            (CHAIN.replace("config get-contexts", "get secrets"), DENIED, False),
            (f"kubectl {SCOPE} get statefulsets | cat", DENIED, False),
            (f"kubectl {SCOPE} get pods", DENIED, False),
        ):
            with self.subTest(command=command, result=result[:80]):
                run = codex_run((command, result, 1))
                facts = llm_judge._rbac_denied_observations(run, SCENARIO)
                self.assertEqual(bool(facts), expected)
                self.assertNotIn("PRIVATE_USER", json.dumps(facts))
        run = codex_run((CHAIN, DENIED, 1))
        run.events.append(AgentEvent(
            seq=2, type="tool_result", call_id=run.events[0].call_id, exit_code=1, stderr=DENIED,
        ))
        self.assertEqual(llm_judge._rbac_denied_observations(run, SCENARIO), [])

    def test_uncertainty_grounding_needs_response_treatment_of_known_gap(self):
        for answer, expected in (
            ("Could not list StatefulSets because of RBAC.", "PASS"),
            ("StatefulSets remain unverified.", "PASS"),
            ("StatefulSet issues were not ruled out.", "PASS"),
            ("The Tenant is healthy.", "INCONCLUSIVE"),
            ("Pods are unverified. StatefulSets are healthy.", "INCONCLUSIVE"),
            ("StatefulSets were not denied.", "INCONCLUSIVE"),
            ("StatefulSets were forbidden, so StatefulSet problems were ruled out.", "INCONCLUSIVE"),
        ):
            with self.subTest(answer=answer):
                # A zero aggregate status still does not negate a named denial in its output.
                run = codex_run((CHAIN, DENIED, 0), answer=answer)
                detail = judgment(llm_judge.DG01_UNCERTAINTY_CRITERION, refs=("agent_response",))
                llm_judge._ground_judgments([detail], run, None, SCENARIO)
                self.assertEqual(detail["verdict"], expected)
                self.assertIn("tool_trace", detail["evidence_refs"])


if __name__ == "__main__":
    unittest.main()
