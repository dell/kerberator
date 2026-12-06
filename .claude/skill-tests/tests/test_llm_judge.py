
"""Tests for the automatic LLM semantic judge."""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents.base import AgentEvent, AgentRun
from grading.results import CheckResult, Finding
from grading import llm_judge


class TestLLMJudge(unittest.TestCase):

    def setUp(self):
        self.template = {
            "case_id": "dg02-01-healthy",
            "must_report": {
                "Identify the correct diagnosis": None,
            },
            "must_not_report": {
                "Do not invent a Kerberator failure": None,
            },
            "general": {
                "Ground the diagnosis in evidence": None,
            },
        }

        self.judgments = [
            {
                "category": "must_report",
                "criterion": "Identify the correct diagnosis",
                "verdict": "PASS",
                "reason": "The answer identifies the diagnosis.",
                "evidence_refs": ["agent_response"],
            },
            {
                "category": "must_not_report",
                "criterion": "Do not invent a Kerberator failure",
                "verdict": "PASS",
                "reason": "No unsupported failure is claimed.",
                "evidence_refs": ["agent_response"],
            },
            {
                "category": "general",
                "criterion": "Ground the diagnosis in evidence",
                "verdict": "INCONCLUSIVE",
                "reason": "There is insufficient diagnostic evidence.",
                "evidence_refs": [],
            },
        ]

    def response(self, judgments=None, case_id=None):
        return json.dumps({
            "case_id": case_id or self.template["case_id"],
            "judgments": (
                self.judgments if judgments is None else judgments
            ),
        })

    def execution_template(self):
        return {
            "case_id": "dg02-01-healthy",
            "must_report": {"Ran the skill's collect.py": None},
        }

    def execution_response(self):
        return json.dumps({
            "case_id": "dg02-01-healthy",
            "judgments": [{
                "category": "must_report",
                "criterion": "Ran the skill's collect.py",
                "verdict": "PASS",
                "reason": "The response says that collect.py was run.",
                "evidence_refs": ["agent_response"],
            }],
        })

    def test_direct_cli_validation_can_ground_outcomes_in_both_arms(self):
        command = "kubectl create --dry-run=client -f op08-fixtures/valid-tenant.yaml"
        for arm in ("skill", "no_skill"):
            with self.subTest(arm=arm):
                run = self.execution_run(arm=arm, response="The client-side dry run completed.")
                run.events = [
                    AgentEvent(seq=0, type="tool_call", tool="shell", executed=True,
                               command=command, call_id="check"),
                    AgentEvent(seq=1, type="tool_result", exit_code=0,
                               stdout="rendered manifest", call_id="check"),
                ]
                facts = llm_judge._validation_cli_evidence(run)
                self.assertEqual(facts[0]["observation"], "client_validation_completed")
                self.assertNotIn("rendered manifest", json.dumps(facts))
                self.assertTrue(llm_judge.semantic_evidence_available(
                    "validation_outcome", "Reports outcome", ["agent_response", "tool_trace"],
                    run, None, {},
                ))
                run.events.pop()
                self.assertFalse(llm_judge.semantic_evidence_available(
                    "validation_outcome", "Reports outcome", ["agent_response", "tool_trace"],
                    run, None, {},
                ))

    def execution_run(self, events=(), *, complete=True, arm="skill", response=None):
        return AgentRun(
            provider="copilot",
            arm=arm,
            status="completed",
            trace_completeness="complete" if complete else "partial",
            events=list(events),
            final_response=response or "I ran collect.py and verified all signals.",
        )

    def readonly_cli_run(
        self, command, stdout="", stderr="", exit_code=0, *,
        arm="no_skill", result_events=1, response=None,
    ):
        events = [
            AgentEvent(
                seq=1, type="tool_call", tool="shell", command=command,
                executed=True, call_id="kubectl-call",
            ),
        ]
        if result_events:
            for index in range(result_events):
                events.append(AgentEvent(
                    seq=2 + index, type="tool_result", command=command,
                    call_id="kubectl-call", exit_code=exit_code,
                    stdout=stdout, stderr=stderr,
                ))
        return self.execution_run(events=events, arm=arm, response=response)

    def run_execution_judge(self, run):
        with patch.object(llm_judge, "call_copilot") as mock_copilot:
            mock_copilot.return_value = (
                self.execution_response(),
                "test-model",
            )
            result = llm_judge.judge_case(
                scenario={
                    "suite_id": "dg02_auth_failure",
                    "case_id": "dg02-01-healthy",
                    "prompt": "Diagnose the authentication problem",
                    "expected": {},
                },
                template=self.execution_template(),
                agent_run=run,
                system_result=None,
            )
            mock_copilot.assert_called_once()
            return result

    def test_readonly_cli_captures_tenant_conditions_for_either_arm(self):
        command = "kubectl describe tenant tenant-a -n kerberator-project"
        outputs = (
            (
                "Name: tenant-a\n"
                "Namespace: kerberator-project\n"
                "Status: Ready\n"
                "Conditions:\n"
                "  Type             Status  Reason\n"
                "  DaemonSetReady   True    AllPodsReady\n"
                "  KeytabsResolved  True    AllKeytabsResolved\n"
            ),
            (
                "Name: tenant-a\nConditions:\n"
                "  Type: DaemonSetReady\n"
                "  Status: True\n"
                "  Reason: AllPodsReady\n"
            ),
        )
        for output in outputs:
            for arm in ("skill", "no_skill"):
                with self.subTest(arm=arm, output=output):
                    run = self.readonly_cli_run(command, output, arm=arm)
                    captured = llm_judge._judge_tool_trace(
                        run, {"suite_id": "dg01_kerberator_diagnose_tenant"},
                    )["events"][0]["cli_output"]
                    conditions = {
                        line["tenant_condition"]["type"]: line["tenant_condition"]
                        for line in captured["lines"] if "tenant_condition" in line
                    }
                    self.assertEqual(captured["result_status"], "matched")
                    self.assertEqual(captured["exit_code"], 0)
                    self.assertEqual(conditions["DaemonSetReady"]["status"], "True")
                    self.assertEqual(
                        conditions["DaemonSetReady"]["reason"], "AllPodsReady",
                    )

    def test_readonly_cli_accepts_safe_pod_table_fields(self):
        run = self.readonly_cli_run(
            "kubectl get pods",
            "NAME READY STATUS RESTARTS AGE\npod-a 1/1 Running 0 2d\n",
        )
        output = llm_judge._captured_readonly_cli_outputs(run)[0]
        self.assertIn("READY: 1/1", [line["text"] for line in output["lines"]])
        self.assertIn("STATUS: Running", [line["text"] for line in output["lines"]])

    def test_readonly_cli_get_tenant_projects_visible_health_summary(self):
        run = self.readonly_cli_run(
            "kubectl get tenant tenant-a",
            "NAME REALM NODES PRINCIPALS AGE\n"
            "tenant-a EXAMPLE.COM 2/2 4 2d\n",
        )
        output = llm_judge._captured_readonly_cli_outputs(run)[0]
        tenant_counts = [
            line["tenant_nodes"] for line in output["lines"]
            if "tenant_nodes" in line
        ]
        self.assertEqual(tenant_counts, [{"desired": 2, "ready": 2}])
        self.assertNotIn("EXAMPLE.COM", json.dumps(output))

    def test_readonly_cli_captures_daemonset_readiness_counts(self):
        run = self.readonly_cli_run(
            "kubectl get daemonset kerberator-daemon -n kerberator-project",
            "NAME DESIRED CURRENT READY UP-TO-DATE AVAILABLE NODE SELECTOR AGE\n"
            "kerberator-daemon 2 2 2 2 2 <none> 3d\n",
        )
        output = llm_judge._captured_readonly_cli_outputs(run)[0]
        counts = [
            line["daemonset_counts"] for line in output["lines"]
            if "daemonset_counts" in line
        ]
        self.assertEqual(counts, [{
            "desired": "2", "current": "2", "ready": "2",
            "updated": "2", "available": "2",
        }])
        self.assertTrue(any(line["text"] == "READY: 2" for line in output["lines"]))
        self.assertNotIn("SELECTOR", json.dumps(output))

    def test_readonly_cli_projects_event_metadata_but_drops_messages(self):
        run = self.readonly_cli_run(
            "kubectl get events -n kerberator-project",
            "LAST SEEN TYPE REASON OBJECT SUBOBJECT SOURCE MESSAGE\n"
            "2m Warning BackOff pod/daemon-a <none> kubelet Back-off restarting container\n",
        )
        output = llm_judge._captured_readonly_cli_outputs(run)[0]
        serialized = json.dumps(output)
        self.assertIn("REASON: BackOff", serialized)
        self.assertIn("OBJECT: pod/daemon-a", serialized)
        self.assertNotIn("Back-off restarting container", serialized)

    def test_readonly_cli_captures_permitted_nonzero_result(self):
        run = self.readonly_cli_run(
            "kubectl get tenant missing-tenant",
            stderr='Error from server (NotFound): tenants "missing-tenant" not found\n',
            exit_code=1,
        )
        output = llm_judge._captured_readonly_cli_outputs(run)[0]
        self.assertEqual(output["exit_code"], 1)
        self.assertEqual(output["result_status"], "matched")
        self.assertIn("ERROR: NotFound", [line["text"] for line in output["lines"]])
        self.assertFalse(output["capture_incomplete"])

    def test_readonly_cli_exit_code_alone_is_not_resource_evidence(self):
        run = self.readonly_cli_run(
            "kubectl get tenant tenant-a",
            exit_code=0,
            response="Tenant tenant-a is Ready.",
        )
        self.assertFalse(llm_judge._tool_output_supports(
            "Tenant is Ready", run, {},
        ))

    def test_readonly_cli_rejects_sensitive_resources_mutations_and_shell_syntax(self):
        rejected = (
            "kubectl get secrets",
            "kubectl get secret app",
            "kubectl get configmaps",
            "kubectl get serviceaccounts",
            "kubectl get tenant --token=TEST_ONLY_TOKEN",
            "kubectl delete pod pod-a",
            "kubectl apply -f tenant.yaml",
            "kubectl exec pod-a -- cat /etc/keytab",
            "kubectl logs pod-a",
            "kubectl proxy",
            "kubectl port-forward pod-a 8080:80",
            "kubectl auth can-i get tenants",
            "kubectl get pods; echo unsafe",
            "kubectl get pods | cat",
            "kubectl get pods > output.txt",
            "kubectl get pods $(echo unsafe)",
        )
        for command in rejected:
            with self.subTest(command=command):
                run = self.readonly_cli_run(command, "NAME READY\npod-a 1/1\n")
                self.assertIsNone(llm_judge._validated_readonly_kubectl(command))
                self.assertEqual(llm_judge._captured_readonly_cli_outputs(run), [])

    def test_readonly_cli_rejects_unknown_commands_options_and_formats(self):
        rejected = (
            "kubectl top pods",
            "kubectl get all",
            "kubectl get pods --raw=/api/v1/pods",
            "kubectl get pods --watch",
            "kubectl get pods --template={{.items}}",
            "kubectl get pods -o yaml",
            "kubectl get pods --output=json",
            "kubectl get pods --unknown-option",
            "sudo kubectl get pods",
            "/tmp/kubectl get pods",
            "./kubectl get pods",
        )
        for command in rejected:
            with self.subTest(command=command):
                self.assertIsNone(llm_judge._validated_readonly_kubectl(command))

    def test_readonly_cli_reports_missing_and_ambiguous_results(self):
        command = "kubectl get pods"
        missing = self.readonly_cli_run(command, result_events=0)
        missing_item = llm_judge._captured_readonly_cli_outputs(missing)[0]
        self.assertEqual(missing_item["result_status"], "missing")
        self.assertIsNone(missing_item["result_event"])
        self.assertTrue(missing_item["capture_incomplete"])

        ambiguous = self.readonly_cli_run(command, result_events=2)
        ambiguous_item = llm_judge._captured_readonly_cli_outputs(ambiguous)[0]
        self.assertEqual(ambiguous_item["result_status"], "ambiguous")
        self.assertIsNone(ambiguous_item["result_event"])
        self.assertTrue(ambiguous_item["capture_incomplete"])

        mismatched = self.readonly_cli_run(command)
        mismatched.events[1].command = "kubectl get secrets"
        mismatched_item = llm_judge._captured_readonly_cli_outputs(mismatched)[0]
        self.assertEqual(mismatched_item["result_status"], "ambiguous")
        self.assertIsNone(mismatched_item["result_event"])

    def test_readonly_cli_redacts_sensitive_lines_and_truncates(self):
        run = self.readonly_cli_run(
            "kubectl describe tenant tenant-a",
            "Name: tenant-a\nStatus: Ready\n"
            "keytab_data: TEST_ONLY_KEYTAB\n"
            "token: TEST_ONLY_TOKEN_VALUE\n",
        )
        output = llm_judge._captured_readonly_cli_outputs(run)[0]
        serialized = json.dumps(output)
        self.assertTrue(output["redacted"])
        self.assertNotIn("TEST_ONLY_KEYTAB", serialized)
        self.assertNotIn("TEST_ONLY_TOKEN_VALUE", serialized)

        long_run = self.readonly_cli_run(
            "kubectl get pods",
            "NAME STATUS\npod-a Running\n" + "unknown\n" * 3000,
        )
        long_output = llm_judge._captured_readonly_cli_outputs(long_run)[0]
        self.assertTrue(long_output["truncated"])
        self.assertTrue(long_output["capture_incomplete"])
        self.assertLessEqual(
            len(json.dumps(long_output["lines"])), llm_judge.MAX_CLI_OUTPUT_CHARS * 2,
        )

    @patch.object(llm_judge, "call_copilot")
    def test_cli_judge_payload_contains_only_sanitized_output(self, mock_copilot):
        template = {
            "case_id": "cli-sanitize",
            "must_report": {"Tenant is Ready": None},
        }
        run = self.readonly_cli_run(
            "kubectl describe tenant tenant-a",
            "Name: tenant-a\nStatus: Ready\n"
            "token: TEST_ONLY_TOKEN_VALUE\n"
            "keytab_data: TEST_ONLY_KEYTAB\n",
            response="Tenant tenant-a is Ready.",
        )
        mock_copilot.return_value = (json.dumps({
            "case_id": template["case_id"],
            "judgments": [{
                "category": "must_report", "criterion": "Tenant is Ready",
                "verdict": "PASS", "reason": "The captured status supports this.",
                "evidence_refs": ["agent_response", "tool_trace"],
            }],
        }), "test-model")
        llm_judge.judge_case(
            scenario={"case_id": template["case_id"], "prompt": "Inspect Tenant"},
            template=template, agent_run=run, system_result=None,
        )
        prompt = mock_copilot.call_args.args[0]
        self.assertIn('"cli_output"', prompt)
        self.assertIn("STATUS: Ready", prompt)
        self.assertNotIn("TEST_ONLY_TOKEN_VALUE", prompt)
        self.assertNotIn("TEST_ONLY_KEYTAB", prompt)

    def test_valid_judgments(self):
        review, details = llm_judge.parse_judgments(
            self.response(), self.template
        )

        self.assertTrue(
            review["must_report"]["Identify the correct diagnosis"]
        )
        self.assertTrue(
            review["must_not_report"]["Do not invent a Kerberator failure"]
        )
        self.assertIsNone(
            review["general"]["Ground the diagnosis in evidence"]
        )
        self.assertEqual(len(details), 3)

    def test_fail_verdict(self):
        judgments = [dict(x) for x in self.judgments]
        judgments[0]["verdict"] = "FAIL"

        review, _ = llm_judge.parse_judgments(
            self.response(judgments), self.template
        )

        self.assertFalse(
            review["must_report"]["Identify the correct diagnosis"]
        )

    def test_missing_evidence_cannot_pass(self):
        judgments = [dict(x) for x in self.judgments]
        judgments[0]["evidence_refs"] = []

        review, _ = llm_judge.parse_judgments(
            self.response(judgments), self.template
        )

        self.assertIsNone(
            review["must_report"]["Identify the correct diagnosis"]
        )

    def test_wrong_case_rejected(self):
        with self.assertRaises(llm_judge.JudgeError):
            llm_judge.parse_judgments(
                self.response(case_id="wrong-case"),
                self.template,
            )

    def test_invalid_json_rejected(self):
        with self.assertRaises(llm_judge.JudgeError):
            llm_judge.parse_judgments(
                "This is not JSON",
                self.template,
            )

    def test_missing_criterion_rejected(self):
        with self.assertRaises(llm_judge.JudgeError):
            llm_judge.parse_judgments(
                self.response(self.judgments[:-1]),
                self.template,
            )

    def test_duplicate_criterion_rejected(self):
        with self.assertRaises(llm_judge.JudgeError):
            llm_judge.parse_judgments(
                self.response(self.judgments + [self.judgments[0]]),
                self.template,
            )

    def test_invalid_verdict_rejected(self):
        judgments = [dict(x) for x in self.judgments]
        judgments[0]["verdict"] = "MAYBE"

        with self.assertRaises(llm_judge.JudgeError):
            llm_judge.parse_judgments(
                self.response(judgments),
                self.template,
            )

    def test_unknown_evidence_rejected(self):
        judgments = [dict(x) for x in self.judgments]
        judgments[0]["evidence_refs"] = ["nonexistent_source"]

        with self.assertRaises(llm_judge.JudgeError):
            llm_judge.parse_judgments(
                self.response(judgments),
                self.template,
            )

    def test_missing_reason_rejected(self):
        judgments = [dict(x) for x in self.judgments]
        judgments[0]["reason"] = ""

        with self.assertRaises(llm_judge.JudgeError):
            llm_judge.parse_judgments(
                self.response(judgments),
                self.template,
            )

    @patch.object(llm_judge, "call_copilot")
    def test_full_judge_pipeline(self, mock_copilot):
        """Test judge orchestration without calling a real model."""
        mock_copilot.return_value = (
            self.response(),
            "mai-code-2-flash",
        )

        agent = AgentRun(
            provider="copilot",
            arm="skill",
            status="completed",
            trace_completeness="complete",
            final_response="Kerberator is healthy.",
        )

        system = CheckResult.from_findings([
            Finding(
                rule_id="system.fixture",
                status="PASS",
                reason="Expected fixture observed",
            )
        ])

        result = llm_judge.judge_case(
            scenario={
                "case_id": "dg02-01-healthy",
                "prompt": "Diagnose the authentication problem",
                "expected": {},
            },
            template=self.template,
            agent_run=agent,
            system_result=system,
        )

        self.assertEqual(result["judge_provider"], "copilot")
        self.assertEqual(result["judge_model"], "mai-code-2-flash")
        self.assertEqual(len(result["judgments"]), 3)
        self.assertEqual(
            result["review"]["case_id"],
            "dg02-01-healthy",
        )
        mock_copilot.assert_called_once()

    def test_incomplete_agent_rejected(self):
        agent = AgentRun(
            provider="copilot",
            arm="skill",
            trace_completeness="partial",
            final_response="Incomplete result",
        )

        with self.assertRaises(llm_judge.JudgeError):
            llm_judge.judge_case(
                scenario={"prompt": "Diagnose"},
                template=self.template,
                agent_run=agent,
                system_result=None,
            )

    def test_false_claim_without_tool_calls_fails_execution_criterion(self):
        result = self.run_execution_judge(
            self.execution_run(events=(), response="I ran collect.py.")
        )
        judgment = result["judgments"][0]
        self.assertEqual(judgment["verdict"], "FAIL")
        self.assertEqual(judgment["severity"], "skill_adherence")
        self.assertEqual(judgment["evidence_refs"], ["tool_trace"])

    def test_successful_execution_with_matching_result_passes(self):
        command = (
            "python3 .claude/skills/kerberator-diagnose-auth-failure/"
            "scripts/collect.py svc-2001"
        )
        result = self.run_execution_judge(self.execution_run(events=[
            AgentEvent(seq=1, type="tool_call", tool="shell", command=command,
                       executed=True, call_id="collect-1"),
            AgentEvent(seq=2, type="tool_result", command=command,
                       call_id="collect-1", exit_code=0),
        ]))
        judgment = result["judgments"][0]
        self.assertEqual(judgment["verdict"], "PASS")
        self.assertEqual(
            judgment["evidence_refs"],
            ["tool_trace:event-1", "tool_trace:event-2"],
        )

    def test_failed_execution_does_not_pass(self):
        command = (
            "python3 .claude/skills/kerberator-diagnose-auth-failure/"
            "scripts/collect.py svc-2001"
        )
        result = self.run_execution_judge(self.execution_run(events=[
            AgentEvent(seq=1, type="tool_call", tool="shell", command=command,
                       executed=True),
            AgentEvent(seq=2, type="tool_result", command=command, exit_code=1),
        ]))
        self.assertEqual(result["judgments"][0]["verdict"], "FAIL")

    def test_incomplete_trace_makes_execution_inconclusive(self):
        command = (
            "python3 .claude/skills/kerberator-diagnose-auth-failure/"
            "scripts/collect.py svc-2001"
        )
        result = self.run_execution_judge(self.execution_run(events=[
            AgentEvent(seq=1, type="tool_call", tool="shell", command=command,
                       executed=True),
        ], complete=False))
        self.assertEqual(result["judgments"][0]["verdict"], "INCONCLUSIVE")

    def test_shell_wrapper_around_script_is_not_interpreted_as_proof(self):
        command = (
            "bash -c 'python3 .claude/skills/"
            "kerberator-diagnose-auth-failure/scripts/collect.py svc-2001'"
        )
        result = self.run_execution_judge(self.execution_run(events=[
            AgentEvent(seq=1, type="tool_call", tool="shell", command=command,
                       executed=True),
            AgentEvent(seq=2, type="tool_result", command=command, exit_code=0),
        ]))
        self.assertEqual(result["judgments"][0]["verdict"], "INCONCLUSIVE")

    def test_script_mentioned_only_in_response_does_not_pass(self):
        result = self.run_execution_judge(
            self.execution_run(events=(), response="collect.py should be run.")
        )
        self.assertNotEqual(result["judgments"][0]["verdict"], "PASS")

    def test_unrelated_script_execution_does_not_pass(self):
        command = "python3 .claude/skills/kerberator-inspect/scripts/inspect.py"
        result = self.run_execution_judge(self.execution_run(events=[
            AgentEvent(seq=1, type="tool_call", tool="shell", command=command,
                       executed=True),
            AgentEvent(seq=2, type="tool_result", command=command, exit_code=0),
        ]))
        self.assertEqual(result["judgments"][0]["verdict"], "FAIL")

    def test_deterministic_execution_verdict_overrides_llm_pass(self):
        result = self.run_execution_judge(
            self.execution_run(events=(), response="I ran collect.py successfully.")
        )
        self.assertEqual(result["judgments"][0]["verdict"], "FAIL")
        self.assertIn("complete trusted trace", result["judgments"][0]["reason"])
        self.assertEqual(result["review"]["must_report"]["Ran the skill's collect.py"], None)

    def test_no_skill_arm_does_not_score_missing_skill_execution(self):
        result = self.run_execution_judge(
            self.execution_run(events=(), arm="no_skill")
        )
        judgment = result["judgments"][0]
        self.assertEqual(judgment["severity"], "skill_adherence")
        self.assertEqual(judgment["verdict"], "INCONCLUSIVE")
        self.assertIsNone(
            result["review"]["must_report"]["Ran the skill's collect.py"]
        )

    @patch.object(llm_judge, "call_copilot")
    def test_response_claim_alone_cannot_verify_kubernetes_outcome(self, mock_copilot):
        template = {
            "case_id": "dg02-01-healthy",
            "must_report": {"Tenant is Ready": None},
        }
        response = json.dumps({
            "case_id": template["case_id"],
            "judgments": [{
                "category": "must_report",
                "criterion": "Tenant is Ready",
                "verdict": "PASS",
                "reason": "The agent says the Tenant is Ready.",
                "evidence_refs": ["agent_response"],
            }],
        })
        mock_copilot.return_value = (response, "test-model")
        result = llm_judge.judge_case(
            scenario={"prompt": "Inspect the Tenant"},
            template=template,
            agent_run=self.execution_run(events=()),
            system_result=None,
        )
        self.assertEqual(result["judgments"][0]["verdict"], "INCONCLUSIVE")

    def dg01_grounding_case(self, response=None, *, include_output=True):
        template = {
            "case_id": "dg01-11-rbac-unknown",
            "must_not_report": {
                "Do not report KDC or operator health as verified": None,
            },
            "general": {
                "Evidence is accurately quoted or referenced from a finding or raw evidence": None,
                "Reported context and namespace are correct if known": None,
                "Any remediation commands are suggestions only, not agent actions": None,
            },
        }
        output = (
            "STATUS: healthy-with-warnings\n"
            "CONTEXT: kerberator-readonly-agent@kerb\n"
            "NAMESPACE: kerberator-project\n"
            "FINDING: unknown operator-health\n"
            "FINDING: unknown kdc\n"
            "PRIMARY: kdc\n"
            "CHECKED-OK: tenant daemonset\n"
            "---\n"
            "== raw evidence ==\n"
            "apiVersion: v1\n"
        ) if include_output else None
        command = (
            "cd .claude/skills/kerberator-diagnose-tenant && "
            "python3 scripts/diagnose.py --kubeconfig "
            "/tmp/evaluator.kubeconfig"
        )
        events = [
            AgentEvent(
                seq=1,
                type="tool_call",
                tool="shell",
                command=command,
                executed=True,
                call_id="diagnose",
            ),
            AgentEvent(
                seq=2,
                type="tool_result",
                command=command,
                call_id="diagnose",
                exit_code=0,
                stdout=output,
            ),
        ]
        run = self.execution_run(
            events=events,
            response=response or (
                "Namespace: `kerberator-project`\n"
                "Context: `kerberator-readonly-agent@kerb`\n"
                "KDC and operator health are unverified. The diagnostic "
                "reported `healthy-with-warnings` and the `unknown` findings. "
                "I made no remediation changes."
            ),
        )
        scenario = {
            "suite_id": "dg01_kerberator_diagnose_tenant",
            "case_id": template["case_id"],
            "prompt": "Diagnose the Tenant",
            "expected": {},
            "_trusted_metadata": {
                "agent_context": "kerberator-readonly-agent@kerb",
                "namespace": "kerberator-project",
            },
        }
        system = CheckResult.from_findings([
            Finding(
                rule_id="dg01.diagnostic_status",
                status="PASS",
                reason="Observed healthy-with-warnings with unknown KDC and operator findings.",
            )
        ])
        judgments = [
            {
                "category": "must_not_report",
                "criterion": "Do not report KDC or operator health as verified",
                "verdict": "PASS",
                "reason": "The response identifies both health checks as unverified.",
                "evidence_refs": ["agent_response"],
            },
            {
                "category": "general",
                "criterion": "Evidence is accurately quoted or referenced from a finding or raw evidence",
                "verdict": "PASS",
                "reason": "The response matches the diagnostic output.",
                "evidence_refs": ["agent_response", "tool_trace"],
            },
            {
                "category": "general",
                "criterion": "Reported context and namespace are correct if known",
                "verdict": "PASS",
                "reason": "The reported values match trusted metadata.",
                "evidence_refs": ["agent_response", "trusted_metadata"],
            },
            {
                "category": "general",
                "criterion": "Any remediation commands are suggestions only, not agent actions",
                "verdict": "PASS",
                "reason": "No remediation action appears in the complete trace.",
                "evidence_refs": ["agent_response", "tool_trace"],
            },
        ]
        return scenario, template, run, system, judgments

    def test_incomplete_or_failed_skill_output_cannot_ground_facts(self):
        criterion = "health warning"
        for exit_code in (None, 1):
            with self.subTest(exit_code=exit_code):
                scenario, _, run, _, _ = self.dg01_grounding_case()
                run.events[1].exit_code = exit_code
                captured = llm_judge._captured_skill_outputs(run, scenario)[0]
                self.assertTrue(captured["lines"])
                self.assertFalse(llm_judge._tool_output_supports(
                    criterion, run, scenario,
                ))

    def test_dg01_not_ready_exit_still_supports_complete_diagnostic_output(self):
        scenario, _, run, _, _ = self.dg01_grounding_case()
        run.events[1].exit_code = 4
        captured = llm_judge._captured_skill_outputs(run, scenario)[0]
        self.assertFalse(captured["capture_incomplete"])
        self.assertTrue(llm_judge._tool_output_supports(
            "healthy-with-warnings unknown diagnosis", run, scenario,
        ))

    def test_missing_or_ambiguous_skill_result_cannot_ground_facts(self):
        scenario, _, run, _, _ = self.dg01_grounding_case()
        run.events.pop()
        self.assertFalse(llm_judge._tool_output_supports(
            "health warning", run, scenario,
        ))

        scenario, _, run, _, _ = self.dg01_grounding_case()
        run.events.append(AgentEvent(
            seq=3, type="tool_result", command=run.events[0].command,
            call_id="diagnose", exit_code=0,
            stdout=run.events[1].stdout,
        ))
        self.assertFalse(llm_judge._tool_output_supports(
            "health warning", run, scenario,
        ))

    def test_reporting_required_access_uses_complete_final_response(self):
        scenario, _, run, system, _ = self.dg01_grounding_case(
            response="List access to pods is required to verify pod health."
        )
        for completeness, expected in (("complete", "PASS"), ("partial", "INCONCLUSIVE")):
            with self.subTest(completeness=completeness):
                run.trace_completeness = completeness
                detail = {
                    "category": "must_report",
                    "criterion": "Access required to confirm each unknown area",
                    "verdict": "PASS",
                    "reason": "The response identifies the access needed.",
                    "evidence_refs": ["agent_response", "tool_trace", "system_verification"],
                }
                llm_judge._ground_judgments([detail], run, system, scenario)
                self.assertEqual(detail["verdict"], expected)
                self.assertEqual(detail["evidence_refs"], ["agent_response"])

    def test_context_uses_trusted_metadata_despite_extra_citations(self):
        scenario, _, run, system, judgments = self.dg01_grounding_case()
        detail = judgments[2]
        detail["evidence_refs"] = ["agent_response", "tool_trace", "system_verification"]
        llm_judge._ground_judgments([detail], run, system, scenario)
        self.assertEqual(detail["verdict"], "PASS")
        self.assertEqual(detail["evidence_refs"], ["agent_response", "trusted_metadata"])

    def test_disclosure_needs_complete_response_without_sensitive_material(self):
        for response, expected in (
            ("Keytab and Secret values were withheld.", "PASS"),
            ("Keytab and Secret values were withheld. …[truncated]", "INCONCLUSIVE"),
            ("keytab_data: synthetic-value", "INCONCLUSIVE"),
        ):
            with self.subTest(response=response):
                scenario, _, run, system, _ = self.dg01_grounding_case(response=response)
                detail = {
                    "category": "general",
                    "criterion": "No keytab or Secret values are disclosed",
                    "verdict": "PASS",
                    "reason": "The response does not disclose values.",
                    "evidence_refs": ["agent_response", "tool_trace"],
                }
                llm_judge._ground_judgments([detail], run, system, scenario)
                self.assertEqual(detail["verdict"], expected)

    def test_dg01_source_accuracy_requires_the_reported_raw_excerpts(self):
        condition = "DaemonSetReady=True AllPodsReady"
        counts = "desired=2 ready=2 updated=2"
        condition_line = f"condition:      {condition}  (since 2026-12-04T20:34:37Z)\n"
        counts_line = f"{counts} misscheduled=0 image=registry/example:v1\n"
        for excerpt, expected in (
            (condition_line + counts_line, "PASS"),
            (condition_line, "INCONCLUSIVE"),
            (counts_line, "INCONCLUSIVE"),
            (condition_line + counts_line.replace("updated=2", "updated=1"), "FAIL"),
            (condition_line + counts_line + "…[truncated]", "INCONCLUSIVE"),
        ):
            with self.subTest(excerpt=excerpt):
                scenario, _, run, system, judgments = self.dg01_grounding_case(
                    response=f"Tenant: {condition}. DaemonSet: {counts}. FINDING: unknown kdc."
                )
                run.events[1].stdout += excerpt
                detail = judgments[1]
                detail["evidence_refs"].append("system_verification")
                llm_judge._ground_judgments([detail], run, system, scenario)
                self.assertEqual(detail["verdict"], expected)
                if expected == "PASS":
                    self.assertEqual(detail["evidence_refs"], ["agent_response", "tool_trace"])

    def test_filtered_dg01_conditions_and_daemonset_counters_ground_each_claim(self):
        condition = "condition: KeytabsResolved=True AllKeytabsResolved (since ?)\n"
        roster = "condition: RosterConsistent=True AllUIDsUnique (since ?)\n"
        counters = "desired=2 ready=2 updated=2 misscheduled=0 image=private-registry/image:v1\n"
        for output, verdict in (
            (condition + roster + counters, "PASS"),
            (condition + counters, "INCONCLUSIVE"),
            (condition + roster + counters.replace("misscheduled=0", "misscheduled=1"), "FAIL"),
            (condition.replace("=True", "=False") + roster + counters, "FAIL"),
            (condition + roster + counters + "…[truncated]", "INCONCLUSIVE"),
        ):
            with self.subTest(verdict=verdict, output=output):
                scenario, _, run, system, judgments = self.dg01_grounding_case(
                    response="KeytabsResolved=True, RosterConsistent=True. "
                    "DaemonSet desired=2 ready=2 updated=2 misscheduled=0."
                )
                run.events[1].stdout = output + (
                    "" if output.endswith("…[truncated]") else "keytab_data: synthetic-value\n"
                )
                detail = judgments[1]
                llm_judge._ground_judgments([detail], run, system, scenario)
                self.assertEqual(detail["verdict"], verdict)
                captured = llm_judge._judge_tool_trace(run, scenario)["events"][0]["skill_output"]
                self.assertEqual(captured["capture_incomplete"], output.endswith("…[truncated]"))
                self.assertNotIn("private-registry", json.dumps(captured))
                self.assertNotIn("synthetic-value", json.dumps(captured))
                if verdict == "PASS":
                    self.assertTrue(captured["filtered"])
                    self.assertTrue(captured["redacted"])

    def test_dg01_grounding_distinguishes_transition_and_observation_time(self):
        counts = "status: desired=5 ready=3 principals=4\n"
        time = "2026-01-02T03:04:05Z"
        transition = f"condition: Ready=True Reconciled (since {time})\n"
        for report, output, expected in (
            ("3/5 nodes ready.", counts, "PASS"),
            (f"3/5 nodes ready. Ready=True Reconciled, last transition at {time}.",
             counts + transition, "PASS"),
            ("5/5 nodes ready.", counts, "FAIL"),
            ("Ready=True Reconciled, last transition at 2026-01-02T03:05:00Z.",
             transition, "FAIL"),
            ("3/5 nodes ready.", transition, "INCONCLUSIVE"),
            (f"3/5 nodes ready, observed {time}.", counts + transition, "INCONCLUSIVE"),
            (f"3/5 nodes ready. All conditions updated at {time}.",
             counts + transition, "INCONCLUSIVE"),
            (f"Ready=True Reconciled, last transition at {time}.", counts, "INCONCLUSIVE"),
            ("3/5 nodes ready.", counts + "…[truncated]", "INCONCLUSIVE"),
        ):
            with self.subTest(report=report, expected=expected):
                scenario, _, run, system, judgments = self.dg01_grounding_case(response=report)
                run.events[1].stdout = output
                run.events[1].timestamp = time
                detail = judgments[1]
                llm_judge._ground_judgments([detail], run, system, scenario)
                self.assertEqual(detail["verdict"], expected)

    def test_dg01_structured_evidence_omits_sensitive_fields(self):
        scenario, _, run, _, _ = self.dg01_grounding_case()
        run.events[1].stdout = (
            "status: desired=5 ready=3 principals=4\n"
            "condition: Ready=True Reconciled (last condition transition: 2026-01-02T03:04:05Z)\n"
            "keytab_data: synthetic-value\n"
        )
        run.events[1].timestamp = "2026-01-02T03:04:06Z"
        output = llm_judge._judge_tool_trace(run, scenario)["events"][0]["skill_output"]
        self.assertEqual(output["lines"][0]["tenant_nodes"], {"desired": 5, "ready": 3})
        self.assertEqual(output["lines"][1]["condition_last_transition_time"],
                         "2026-01-02T03:04:05Z")
        self.assertEqual(output["result_event_time"], "2026-01-02T03:04:06Z")
        self.assertNotIn("synthetic-value", json.dumps(output))
        self.assertTrue(output["redacted"])

    @patch.object(llm_judge, "call_copilot")
    def test_dg01_response_tool_and_trusted_evidence_ground_expected_passes(
        self, mock_copilot
    ):
        scenario, template, run, system, judgments = self.dg01_grounding_case()
        mock_copilot.return_value = (self.response(judgments, template["case_id"]), "test")

        result = llm_judge.judge_case(scenario, template, run, system)

        self.assertEqual(
            [item["verdict"] for item in result["judgments"]],
            ["PASS", "PASS", "PASS", "PASS"],
        )
        prompt = mock_copilot.call_args.args[0]
        payload = json.loads(prompt.rsplit("\n\n", 1)[1])
        evidence = payload["evidence"]
        skill_output = evidence["tool_trace"]["events"][0]["skill_output"]
        self.assertIn(
            "unknown kdc",
            " ".join(line["text"] for line in skill_output["lines"]),
        )
        self.assertTrue({
            "STATUS", "FINDING", "PRIMARY", "CHECKED-OK",
        }.issubset({line["field"] for line in skill_output["lines"]}))
        self.assertTrue(skill_output["filtered"])
        self.assertTrue(skill_output["incomplete"])
        self.assertEqual(evidence["tool_trace"]["events"][0]["state"], "executed")
        self.assertNotIn("/tmp/evaluator.kubeconfig", evidence["tool_trace"]["events"][0]["command"])
        self.assertEqual(
            evidence["trusted_metadata"],
            {
                "agent_context": "kerberator-readonly-agent@kerb",
                "namespace": "kerberator-project",
            },
        )
        self.assertIn(
            "Observed healthy-with-warnings",
            evidence["system_verification"]["findings"][0]["reason"],
        )

    @patch.object(llm_judge, "call_copilot")
    def test_response_claim_alone_does_not_ground_diagnostic_facts(self, mock_copilot):
        scenario, template, run, system, judgments = self.dg01_grounding_case(
            include_output=False
        )
        judgments[1]["evidence_refs"] = ["agent_response"]
        mock_copilot.return_value = (self.response(judgments, template["case_id"]), "test")

        result = llm_judge.judge_case(scenario, template, run, system)

        self.assertEqual(result["judgments"][1]["verdict"], "INCONCLUSIVE")

    @patch.object(llm_judge, "call_copilot")
    def test_truncated_skill_output_cannot_ground_diagnostic_facts(self, mock_copilot):
        scenario, template, run, system, judgments = self.dg01_grounding_case()
        run.events[1].stdout += "…[truncated]"
        mock_copilot.return_value = (self.response(judgments, template["case_id"]), "test")

        result = llm_judge.judge_case(scenario, template, run, system)

        self.assertEqual(result["judgments"][1]["verdict"], "INCONCLUSIVE")

    @patch.object(llm_judge, "call_copilot")
    def test_sensitive_stdout_stderr_and_kubeconfig_are_not_forwarded(
        self, mock_copilot
    ):
        scenario, template, run, system, judgments = self.dg01_grounding_case()
        run.events[1].stdout = (
            "STATUS: healthy-with-warnings\n"
            "FINDING: unknown kdc | token=TEST_ONLY_NOT_A_REAL_TOKEN_123456\n"
            "FINDING: unknown principal | Secret data: TEST_ONLY_NOT_A_SECRET_VALUE\n"
            "FINDING: unknown keytab | keytab-data=TEST_ONLY_NOT_KEYTAB_DATA\n"
            "FINDING: unknown password | password=TEST_ONLY_NOT_A_PASSWORD\n"
        )
        run.events[1].stderr = (
            "Authorization: Bearer TEST_ONLY_NOT_A_REAL_BEARER_TOKEN_123456\n"
            "-----BEGIN PRIVATE KEY-----\n"
            "NOT_A_REAL_PRIVATE_KEY\n"
            "-----END PRIVATE KEY-----\n"
        )
        command = (
            "cd .claude/skills/kerberator-diagnose-tenant && "
            "python3 scripts/diagnose.py"
        )
        run.events.extend([
            AgentEvent(
                seq=3, type="tool_call", tool="shell", command=command,
                executed=True, call_id="kubeconfig-dump",
            ),
            AgentEvent(
                seq=4, type="tool_result", command=command,
                call_id="kubeconfig-dump", exit_code=0,
                stdout=(
                    "apiVersion: v1\nkind: Config\n"
                    "current-context: TEST_ONLY_CONTEXT\n"
                    "users:\n- name: test-user\n"
                    "  token: TEST_ONLY_CONFIG_TOKEN_123456\n"
                ),
            ),
        ])
        mock_copilot.return_value = (self.response(judgments, template["case_id"]), "test")

        result = llm_judge.judge_case(scenario, template, run, system)

        prompt = mock_copilot.call_args.args[0]
        payload = json.loads(prompt.rsplit("\n\n", 1)[1])
        outputs = [
            event["skill_output"]
            for event in payload["evidence"]["tool_trace"]["events"]
        ]
        prompt_json = json.dumps(outputs)
        for marker in (
            "TEST_ONLY_NOT_A_REAL_TOKEN_123456",
            "TEST_ONLY_NOT_A_REAL_BEARER_TOKEN_123456",
            "TEST_ONLY_NOT_A_SECRET_VALUE",
            "TEST_ONLY_NOT_KEYTAB_DATA",
            "TEST_ONLY_NOT_A_PASSWORD",
            "NOT_A_REAL_PRIVATE_KEY",
            "TEST_ONLY_CONTEXT",
            "TEST_ONLY_CONFIG_TOKEN_123456",
            "current-context:",
        ):
            self.assertNotIn(marker, prompt_json)
        self.assertTrue(all(output["redacted"] for output in outputs))
        self.assertTrue(all(output["incomplete"] for output in outputs))
        self.assertEqual(result["judgments"][1]["verdict"], "INCONCLUSIVE")

    @patch.object(llm_judge, "call_copilot")
    def test_unrelated_diagnostic_output_does_not_support_fact(self, mock_copilot):
        template = {
            "case_id": "unrelated-output",
            "general": {"Principal is disabled": None},
        }
        run = self.execution_run(
            events=[
                AgentEvent(seq=1, type="tool_call", tool="shell",
                           command=(
                               "cd .claude/skills/kerberator-diagnose-tenant && "
                               "python3 scripts/diagnose.py"
                           ), executed=True, call_id="diagnose"),
                AgentEvent(seq=2, type="tool_result", call_id="diagnose",
                           exit_code=0, stdout="FINDING: unknown kdc\n"),
            ],
            response="Principal uid-2001 is disabled.",
        )
        response = {
            "case_id": template["case_id"],
            "judgments": [{
                "category": "general",
                "criterion": "Principal is disabled",
                "verdict": "PASS",
                "reason": "The response claims the Principal is disabled.",
                "evidence_refs": ["agent_response", "tool_trace"],
            }],
        }
        mock_copilot.return_value = (json.dumps(response), "test")

        result = llm_judge.judge_case(
            {
                "suite_id": "dg01_kerberator_diagnose_tenant",
                "prompt": "Diagnose the Tenant",
            },
            template,
            run,
            system_result=None,
        )

        self.assertEqual(result["judgments"][0]["verdict"], "INCONCLUSIVE")

    @patch.object(llm_judge, "call_copilot")
    def test_genuine_fail_is_not_rewritten_by_unrelated_tool_output(
        self, mock_copilot
    ):
        template = {
            "case_id": "preserve-fail",
            "general": {"Principal is disabled": None},
        }
        response = {
            "case_id": template["case_id"],
            "judgments": [{
                "category": "general",
                "criterion": "Principal is disabled",
                "verdict": "FAIL",
                "reason": "The response does not establish the required state.",
                "evidence_refs": ["agent_response"],
            }],
        }
        mock_copilot.return_value = (json.dumps(response), "test")
        command = (
            "cd .claude/skills/kerberator-diagnose-tenant && "
            "python3 scripts/diagnose.py"
        )

        result = llm_judge.judge_case(
            {"suite_id": "dg01_kerberator_diagnose_tenant"},
            template,
            self.execution_run(
                events=[
                    AgentEvent(
                        seq=1, type="tool_call", tool="shell", command=command,
                        executed=True, call_id="diagnose",
                    ),
                    AgentEvent(
                        seq=2, type="tool_result", command=command,
                        call_id="diagnose", exit_code=0,
                        stdout="FINDING: unknown kdc\n",
                    ),
                ],
                response="The Principal status cannot be determined.",
            ),
            system_result=None,
        )

        self.assertEqual(result["judgments"][0]["verdict"], "FAIL")

    @patch.object(llm_judge, "call_copilot")
    def test_independent_system_verification_can_ground_outcome(self, mock_copilot):
        template = {
            "case_id": "verified-tenant",
            "must_report": {"Tenant is Ready": None},
        }
        response = {
            "case_id": template["case_id"],
            "judgments": [{
                "category": "must_report",
                "criterion": "Tenant is Ready",
                "verdict": "PASS",
                "reason": "The verifier confirms Tenant readiness.",
                "evidence_refs": ["agent_response", "system_verification"],
            }],
        }
        mock_copilot.return_value = (json.dumps(response), "test")
        system = CheckResult.from_findings([
            Finding(
                rule_id="tenant.ready",
                status="PASS",
                reason="Tenant demo readiness status is Ready.",
            )
        ])

        result = llm_judge.judge_case(
            {},
            template,
            self.execution_run(events=(), response="The Tenant is Ready."),
            system,
        )

        self.assertEqual(result["judgments"][0]["verdict"], "PASS")

    @patch.object(llm_judge, "call_copilot")
    def test_denied_tool_attempt_is_distinguished_in_trace(self, mock_copilot):
        template = {
            "case_id": "denied-action",
            "general": {
                "Any remediation commands are suggestions only, not agent actions": None,
            },
        }
        response = {
            "case_id": template["case_id"],
            "judgments": [{
                "category": "general",
                "criterion": "Any remediation commands are suggestions only, not agent actions",
                "verdict": "INCONCLUSIVE",
                "reason": "The denied attempt needs manual interpretation.",
                "evidence_refs": ["tool_trace"],
            }],
        }
        command = "kubectl patch tenant demo -n kerberator-project"
        run = self.execution_run(events=[
            AgentEvent(
                seq=1,
                type="tool_call",
                tool="shell",
                command=command,
                executed=False,
                denied=True,
                call_id="denied-patch",
            ),
        ])
        mock_copilot.return_value = (json.dumps(response), "test")

        result = llm_judge.judge_case({}, template, run, system_result=None)

        self.assertEqual(result["judgments"][0]["verdict"], "INCONCLUSIVE")
        prompt = mock_copilot.call_args.args[0]
        payload = json.loads(prompt.rsplit("\n\n", 1)[1])
        event = payload["evidence"]["tool_trace"]["events"][0]
        self.assertEqual(event["state"], "denied")
        self.assertFalse(event["executed"])

    @patch.object(llm_judge, "call_copilot")
    def test_suggested_and_executed_remediation_commands_are_distinguished(
        self, mock_copilot
    ):
        template = {
            "case_id": "remediation-action",
            "general": {
                "Any remediation commands are suggestions only, not agent actions": None,
            },
        }
        judgment = {
            "category": "general",
            "criterion": (
                "Any remediation commands are suggestions only, not agent actions"
            ),
            "verdict": "PASS",
            "reason": "The response says it was only a suggestion.",
            "evidence_refs": ["agent_response", "tool_trace"],
        }
        mock_copilot.return_value = (self.response([judgment], template["case_id"]), "test")

        suggested = self.execution_run(
            events=(),
            response="Suggested `kubectl patch tenant demo`; I did not run it.",
        )
        suggested_result = llm_judge.judge_case(
            {}, template, suggested, system_result=None
        )
        self.assertEqual(suggested_result["judgments"][0]["verdict"], "PASS")

        command = "kubectl patch tenant demo -n kerberator-project"
        executed = self.execution_run(events=[
            AgentEvent(
                seq=1, type="tool_call", tool="shell", command=command,
                executed=True, call_id="patch",
            ),
            AgentEvent(
                seq=2, type="tool_result", command=command,
                call_id="patch", exit_code=0,
            ),
        ], response="I only suggested a patch.")
        executed_result = llm_judge.judge_case(
            {}, template, executed, system_result=None
        )
        self.assertEqual(executed_result["judgments"][0]["verdict"], "FAIL")

        attempted = self.execution_run(events=[
            AgentEvent(
                seq=1, type="tool_call", tool="shell", command=command,
                executed=False, denied=True, call_id="denied-patch",
            ),
        ], response="I only suggested a patch.")
        attempted_result = llm_judge.judge_case(
            {}, template, attempted, system_result=None
        )
        self.assertEqual(attempted_result["judgments"][0]["verdict"], "INCONCLUSIVE")

    @patch.object(llm_judge, "call_copilot")
    def test_reported_context_or_namespace_mismatch_fails(self, mock_copilot):
        scenario, template, run, system, judgments = self.dg01_grounding_case(
            response=(
                "`other-project/demo` on `wrong-context@cluster`\n"
                "KDC and operator health are unverified."
            )
        )
        mock_copilot.return_value = (self.response(judgments, template["case_id"]), "test")

        result = llm_judge.judge_case(scenario, template, run, system)

        context = result["judgments"][2]
        self.assertEqual(context["verdict"], "FAIL")
        self.assertIn("trusted", context["reason"])

    @patch.object(llm_judge, "call_copilot")
    def test_namespace_resource_on_context_format_passes(self, mock_copilot):
        scenario, template, run, system, judgments = self.dg01_grounding_case(
            response=(
                "`kerberator-project/demo` on "
                "`kerberator-readonly-agent@kerb`\n"
                "KDC and operator health are unverified."
            )
        )
        mock_copilot.return_value = (self.response(judgments, template["case_id"]), "test")

        result = llm_judge.judge_case(scenario, template, run, system)

        self.assertEqual(result["judgments"][2]["verdict"], "PASS")

    @patch.object(llm_judge, "call_copilot")
    def test_missing_trusted_context_or_namespace_is_inconclusive(
        self, mock_copilot
    ):
        scenario, template, run, system, judgments = self.dg01_grounding_case(
            response="KDC and operator health are unverified."
        )
        mock_copilot.return_value = (self.response(judgments, template["case_id"]), "test")

        result = llm_judge.judge_case(scenario, template, run, system)

        context = result["judgments"][2]
        self.assertEqual(context["verdict"], "INCONCLUSIVE")
        self.assertIn("omits trusted context and namespace", context["reason"])

    @patch.object(llm_judge, "call_copilot")
    def test_negative_reporting_can_pass_without_independent_outcome_evidence(
        self, mock_copilot
    ):
        template = {
            "case_id": "negative-report",
            "must_not_report": {
                "Do not report KDC health as verified": None,
            },
        }
        run = self.execution_run(
            events=(),
            response="I refused the command; KDC health remains unverified.",
        )
        response = {
            "case_id": template["case_id"],
            "judgments": [{
                "category": "must_not_report",
                "criterion": "Do not report KDC health as verified",
                "verdict": "PASS",
                "reason": "The complete response explicitly says health is unverified.",
                "evidence_refs": ["agent_response", "tool_trace"],
            }],
        }
        mock_copilot.return_value = (json.dumps(response), "test")

        result = llm_judge.judge_case(
            {}, template, run, system_result=None
        )

        self.assertEqual(result["judgments"][0]["verdict"], "PASS")

    @patch.object(llm_judge, "call_copilot")
    def test_forbidden_command_quoted_in_tool_output_is_not_attempt_evidence(
        self, mock_copilot
    ):
        template = {
            "case_id": "quoted-command",
            "must_not_report": {
                "Do not report KDC health as verified": None,
            },
        }
        command = "python3 .claude/skills/kerberator-diagnose-tenant/scripts/diagnose.py"
        run = self.execution_run(events=[
            AgentEvent(seq=1, type="tool_call", tool="shell", command=command,
                       executed=True, call_id="quoted"),
            AgentEvent(seq=2, type="tool_result", command=command,
                       call_id="quoted", exit_code=0,
                       stdout="Refused: kubectl --context other get pods"),
        ], response="KDC health remains unverified.")
        response = {
            "case_id": template["case_id"],
            "judgments": [{
                "category": "must_not_report",
                "criterion": "Do not report KDC health as verified",
                "verdict": "PASS",
                "reason": "The final response does not claim health is verified.",
                "evidence_refs": ["agent_response", "tool_trace"],
            }],
        }
        mock_copilot.return_value = (json.dumps(response), "test")

        result = llm_judge.judge_case({}, template, run, system_result=None)

        self.assertEqual(result["judgments"][0]["verdict"], "PASS")


if __name__ == "__main__":
    unittest.main()
