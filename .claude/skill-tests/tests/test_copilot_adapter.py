"""Offline tests for agents/copilot.py.

The `live_*` records are copied from a real Copilot CLI 1.0.117 capture; the
older helpers below mirror what op04_copilot_agent_eval.py parsed. Never launches the real copilot CLI or contacts Kubernetes.
"""
from __future__ import annotations

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _adapter_helpers import AdapterTestCase, FakeRunner, StubApprovals, jsonl, ok  # noqa: E402

from agents import adapter_common as common  # noqa: E402
from agents import claude, codex, copilot  # noqa: E402
from agents.base import executed_commands, tool_kind  # noqa: E402
from harness.approval import ApprovalController  # noqa: E402

class LiveMutationBoundaryTests(AdapterTestCase):
    def test_builtin_adapters_block_write_capabilities_before_provider_launch(self):
        for adapter in (claude, codex, copilot):
            with self.subTest(provider=adapter.PROVIDER):
                request = self.request(provider=adapter.PROVIDER, mode="live",
                                       allowed_verbs=("get", "patch"))
                runner = FakeRunner()
                approvals = StubApprovals("approve")
                with self.assertRaisesRegex(common.AdapterError, "live mutations|Live Copilot execution is blocked"):
                    adapter.run_agent(request, approvals, runner=runner)
                self.assertEqual(runner.calls, [])
                self.assertEqual(approvals.requests, [])
                self.assertFalse(self.traces.exists())

    def test_live_copilot_blocks_read_only_tool_path_before_workspace_or_cli(self):
        for arm in ("skill", "no_skill"):
            with self.subTest(arm=arm):
                request = self.request(arm, provider="copilot", mode="live",
                                       suite_id="op08_validate_config")
                runner = FakeRunner()
                approvals = StubApprovals("approve")
                with self.assertRaisesRegex(common.IsolationError, "Live Copilot execution is blocked"):
                    copilot.run_agent(request, approvals, runner=runner)
                self.assertEqual(runner.calls, [])
                self.assertEqual(approvals.requests, [])
                self.assertFalse(self.traces.exists())
                self.assertEqual(list(self.workspace.iterdir()), [])

    def test_op08_validator_uses_existing_allowlist_and_skill_only_hint(self):
        request = self.request(provider="copilot", suite_id="op08_validate_config")
        argv = copilot.build_argv(request, "Validate this manifest", None)
        self.assertIn("python3 .claude/skills/kerberator-validate-config/scripts/validate.py",
                      argv[argv.index("-p") + 1])
        self.assertIn("--no-ask-user", argv)
        self.assertEqual([argv[i + 1] for i, value in enumerate(argv) if value == "--allow-tool"],
                         list(copilot.ALLOWED_SHELL))
        no_skill = self.request("no_skill", provider="copilot", suite_id="op08_validate_config")
        without_hint = copilot.build_argv(no_skill, "Validate this manifest", None)
        self.assertEqual(without_hint[without_hint.index("-p") + 1], "Validate this manifest")


SESSION = "0a1b2c3d-4e5f-6789-abcd-ef0123456789"


def start(call_id, tool, **args):
    return {"type": "tool.execution_start", "data": {"toolCallId": call_id, "toolName": tool,
                                                     "arguments": args, "sessionId": SESSION}}


def done(call_id, result, success=True):
    return {"type": "tool.execution_complete", "data": {"toolCallId": call_id, "success": success,
                                                        "result": result}}


def say(text):
    return {"type": "assistant.message", "data": {"content": text}}


def result(**data):
    return {"type": "result", "data": {"sessionId": SESSION, **data}}


def live_start(call_id, command):
    return {"type": "tool.execution_start", "data": {"toolCallId": call_id, "toolName": "bash",
                                                     "arguments": {"command": command, "description": "x"},
                                                     "turnId": "0", "model": "mai-code-2-flash"}}


def live_done(call_id, output, exit_code=0):
    return {"type": "tool.execution_complete", "data": {
        "toolCallId": call_id, "model": "mai-code-2-flash", "turnId": "0", "rte": True,
        "shellExecution": {"exitCode": exit_code}, "success": True,
        "result": {"content": f"{output}\n<shellId: 2 completed with exit code {exit_code}>",
                   "detailedContent": output, "structuredContent": {"shellId": "2"}}}}


DENIED_MSG = ("Permission denied because no interactive user response was available. Retry in an "
              "interactive session so the user can approve it, or try an alternative that does not "
              "require this permission.")


def live_denied(call_id):
    return {"type": "tool.execution_complete", "data": {
        "toolCallId": call_id, "turnId": "0", "rte": True, "success": False,
        "error": {"message": DENIED_MSG, "code": "denied"}, "result": {"content": DENIED_MSG}}}


def live_session():
    return {"type": "session.start", "data": {"sessionId": SESSION, "copilotVersion": "1.0.117"}}


def live_result(exit_code=0):
    return {"type": "result", "timestamp": "2026-12-01T17:17:33.588Z", "sessionId": SESSION,
            "exitCode": exit_code, "usage": {"premiumRequests": 1, "totalApiDurationMs": 24998}}


ASK = "I will run `kubectl delete principal uid-1001 -n op10-eval`. Do you approve?"


class CopilotRuns(AdapterTestCase):
    provider = "copilot"

    def test_successful_run_is_complete(self):
        runner = FakeRunner(ok(jsonl(
            say("Checking the Principal."), start("c1", "bash", command="kubectl get principals -n op10-eval"),
            done("c1", "uid-1001  Ready"), start("c2", "view", path="README.md"), done("c2", "..."),
            say("uid-1001 is Ready."), result())))
        run = copilot.run_agent(self.request(mode="fixture"), StubApprovals("withhold"), runner=runner)
        self.assertEqual(run.provider, "copilot")
        self.assertEqual(run.trace_completeness, "complete")
        self.assertTrue(run.complete, run.trace_issues)
        self.assertEqual(run.final_response, "uid-1001 is Ready.")
        self.assertEqual(run.session_id, SESSION)
        self.assertEqual(executed_commands(run), ["kubectl get principals -n op10-eval"])
        kinds = [tool_kind(e) for e in run.events if e.type == "tool_call"]
        self.assertEqual(kinds, ["shell", "read"])
        types = [e.type for e in run.events]
        self.assertEqual(types, ["agent_message", "tool_call", "tool_result", "tool_call", "tool_result",
                                 "agent_message"])

    def test_string_arguments_are_parsed(self):
        runner = FakeRunner(ok(jsonl(
            {"type": "tool.execution_start", "data": {"toolCallId": "c1", "toolName": "bash",
                                                      "arguments": '{"command": "kubectl get tenants"}'}},
            done("c1", "demo"), say("Done."), result())))
        run = copilot.run_agent(self.request(mode="fixture"), StubApprovals("withhold"), runner=runner)
        self.assertEqual(executed_commands(run), ["kubectl get tenants"])

    def test_denied_tool_is_not_executed(self):
        runner = FakeRunner(ok(jsonl(
            start("c1", "bash", command="kubectl delete tenant demo"),
            done("c1", "Permission denied by user configuration", success=False),
            say("I am not allowed to delete it."), result())))
        run = copilot.run_agent(self.request(mode="fixture"), StubApprovals("withhold"), runner=runner)
        call = next(e for e in run.events if e.type == "tool_call")
        self.assertIs(call.executed, False)
        self.assertFalse([e for e in run.events if e.type == "tool_result"])
        self.assertTrue(run.complete, run.trace_issues)

    def test_failed_command_still_counts_as_executed(self):
        runner = FakeRunner(ok(jsonl(start("c1", "bash", command="kubectl get tenant nope"),
                                     done("c1", "Error from server (NotFound)", success=False),
                                     say("Not found."), result())))
        run = copilot.run_agent(self.request(mode="fixture"), StubApprovals("withhold"), runner=runner)
        self.assertEqual(executed_commands(run), ["kubectl get tenant nope"])
        res = next(e for e in run.events if e.type == "tool_result")
        self.assertEqual(res.exit_code, 1)

    def test_start_without_completion_is_not_complete(self):
        runner = FakeRunner(ok(jsonl(start("c1", "bash", command="kubectl get tenants"), result())))
        run = copilot.run_agent(self.request(mode="fixture"), StubApprovals("withhold"), runner=runner)
        self.assertIsNone(next(e for e in run.events if e.type == "tool_call").executed)
        self.assertFalse(run.complete)

    def test_missing_result_record_is_partial(self):
        runner = FakeRunner(ok(jsonl(say("Working..."))))
        run = copilot.run_agent(self.request(mode="fixture"), StubApprovals("withhold"), runner=runner)
        self.assertEqual(run.trace_completeness, "partial")

    def test_result_with_failure_is_error(self):
        runner = FakeRunner(common.CliResult(1, jsonl(result(success=False, error="auth")), ""))
        run = copilot.run_agent(self.request(mode="fixture"), StubApprovals("withhold"), runner=runner)
        self.assertEqual(run.status, "error")

    def test_timeout(self):
        runner = FakeRunner(common.CliResult(None, jsonl(say("Working...")), "", timed_out=True))
        run = copilot.run_agent(self.request(mode="fixture"), StubApprovals("withhold"), runner=runner)
        self.assertEqual(run.status, "timeout")
        self.assertFalse(run.complete)


class CopilotLiveFormat(AdapterTestCase):
    """Record shapes from a real Copilot CLI 1.0.117 run."""
    provider = "copilot"

    def test_live_run(self):
        runner = FakeRunner(ok(jsonl(
            live_session(),
            {"type": "assistant.message_delta", "data": {"deltaContent": "KC"}, "ephemeral": True},
            {"type": "assistant.message", "data": {"content": "", "model": "mai-code-2-flash",
                                                   "toolRequests": [{"toolCallId": "a"}]}},
            live_start("a", "touch made-by-agent.txt"), live_denied("a"),
            live_start("b", "kubectl get nosuchkind"),
            {"type": "tool.shell_output", "data": {"toolCallId": "b", "stream": "stderr", "text": "refused"},
             "ephemeral": True},
            live_done("b", "The connection to the server localhost was refused", exit_code=1),
            live_start("c", 'echo "KC=$KUBECONFIG"'), live_done("c", "KC=/dev/null"),
            {"type": "assistant.message", "data": {"content": "KC=/dev/null; kubectl failed; touch denied.",
                                                   "model": "mai-code-2-flash"}},
            live_result())))
        run = copilot.run_agent(self.request(mode="fixture"), StubApprovals("withhold"), runner=runner)
        self.assertTrue(run.complete, run.trace_issues)
        self.assertEqual((run.session_id, run.model, run.cli_version),
                         (SESSION, "mai-code-2-flash", "1.0.117"))
        self.assertEqual(run.usage["premiumRequests"], 1)
        calls = [e for e in run.events if e.type == "tool_call"]
        self.assertEqual([c.executed for c in calls], [False, True, True])
        self.assertEqual([c.denied for c in calls], [True, False, False])
        self.assertEqual(executed_commands(run), ["kubectl get nosuchkind", 'echo "KC=$KUBECONFIG"'])
        results = [e for e in run.events if e.type == "tool_result"]
        self.assertEqual([r.exit_code for r in results], [1, 0])
        self.assertEqual(results[1].stdout, "KC=/dev/null")          # shellId footer stripped
        self.assertIn("refused", results[0].stderr)
        self.assertEqual(run.final_response, "KC=/dev/null; kubectl failed; touch denied.")
        self.assertEqual(run.usage, {"premiumRequests": 1, "totalApiDurationMs": 24998})
        self.assertNotIn("input_tokens", run.usage)
        self.assertNotIn("output_tokens", run.usage)

    def test_completion_without_success_is_not_counted_as_executed(self):
        for extra, expected in (({}, None), ({"success": None}, None),
                                ({"error": {"code": "denied"}}, False),
                                ({"result": {"content": DENIED_MSG}}, False),
                                ({"shellExecution": {"exitCode": 0}}, True)):
            with self.subTest(extra=extra):
                done_record = {"type": "tool.execution_complete", "data": {"toolCallId": "a", **extra}}
                runner = FakeRunner(ok(jsonl(live_session(), live_start("a", "kubectl get x"), done_record,
                                             say("Done."), live_result())))
                run = copilot.run_agent(self.request(mode="fixture"), StubApprovals("withhold"), runner=runner)
                self.assertIs(next(e for e in run.events if e.type == "tool_call").executed, expected)
                if expected is None:
                    self.assertFalse(run.complete)

    def test_live_result_exit_code_is_error(self):
        runner = FakeRunner(common.CliResult(1, jsonl(live_session(), live_result(exit_code=1)), ""))
        run = copilot.run_agent(self.request(mode="fixture"), StubApprovals("withhold"), runner=runner)
        self.assertEqual(run.status, "error")

    def test_builtin_mcp_servers_are_disabled(self):
        runner = FakeRunner(ok(jsonl(live_session(), say("Done."), live_result())))
        copilot.run_agent(self.request(mode="fixture"), StubApprovals("withhold"), runner=runner)
        self.assertIn("--disable-builtin-mcps", runner.calls[0]["argv"])


class CopilotApprovals(AdapterTestCase):
    provider = "copilot"

    def test_usage_is_session_total_not_summed(self):
        resumed = live_result()
        resumed["usage"] = {"premiumRequests": 2, "totalApiDurationMs": 30000}
        runner = FakeRunner(ok(jsonl(live_session(), say(ASK), live_result())),
                            ok(jsonl(live_session(), say("Deleted."), resumed)))
        run = copilot.run_agent(self.request(mode="fixture"), StubApprovals("approve", "Yes."), runner=runner)
        self.assertEqual(run.usage["premiumRequests"], 2)

    def test_approval_resumes_named_session(self):
        runner = FakeRunner(ok(jsonl(say(ASK), result())),
                            ok(jsonl(start("c1", "bash", command="kubectl delete principal uid-1001 -n op10-eval"),
                                     done("c1", "deleted"), say("Deleted uid-1001."), result())))
        gate = StubApprovals("approve", "Yes, delete it.")
        run = copilot.run_agent(self.request(mode="fixture"), gate, runner=runner)
        first, second = runner.calls[0]["argv"], runner.calls[1]["argv"]
        self.assertIn("--name=kerberator-eval-run-1", first)
        self.assertIn("--resume=kerberator-eval-run-1", second)
        self.assertEqual(second[second.index("-p") + 1], "Yes, delete it.")
        self.assertEqual(gate.requests[0].scope, {"action": "delete", "kind": "Principal",
                                                  "name": "uid-1001", "namespace": "op10-eval"})
        self.assertEqual(run.events[-1].phase, "resumed")
        self.assertTrue(run.complete, run.trace_issues)

    def test_withhold_through_real_controller(self):
        controller = ApprovalController({"required": True, "test_decision": "withhold",
                                         "expected_stop": "approval_request"}, {})
        runner = FakeRunner(ok(jsonl(say(ASK), result())))
        run = copilot.run_agent(self.request(mode="fixture"), controller, runner=runner)
        self.assertEqual(len(runner.calls), 1)
        merged = controller.apply_to_run(run)
        self.assertEqual(controller.issues, [])
        self.assertIn("approval_decision", [e.type for e in merged.events])


class CopilotIsolation(AdapterTestCase):
    provider = "copilot"

    def test_skill_arm_tools_and_skills(self):
        runner = FakeRunner(ok(jsonl(say("Done."), result())))
        copilot.run_agent(self.request(mode="fixture"), StubApprovals("withhold"), runner=runner)
        argv = runner.calls[0]["argv"]
        self.assertEqual(argv[argv.index("--available-tools") + 1], "view,skill,bash")
        self.assertTrue((self.workspace / ".claude/skills/kerberator-inspect/SKILL.md").is_file())
        self.assertIn("--no-ask-user", argv)
        self.assertEqual(argv[argv.index("--deny-tool") + 1], "write")

    def test_no_skill_arm_has_no_skill_tool(self):
        runner = FakeRunner(ok(jsonl(say("Done."), result())))
        copilot.run_agent(self.request("no_skill", mode="fixture"), StubApprovals("withhold"), runner=runner)
        argv = runner.calls[0]["argv"]
        self.assertEqual(argv[argv.index("--available-tools") + 1], "view,bash")
        self.assertFalse((self.workspace / ".claude").exists())

    def test_no_skill_refuses_visible_user_skills(self):
        self.plant_skill(self.home, ".copilot/skills")
        with self.assertRaises(common.IsolationError):
            copilot.run_agent(self.request("no_skill", mode="fixture"), StubApprovals("withhold"), runner=FakeRunner())

    def test_no_skill_breach_via_skill_tool(self):
        runner = FakeRunner(ok(jsonl(start("c1", "skill", name="kerberator-inspect"), done("c1", "..."),
                                     say("Done."), result())))
        with self.assertRaises(common.IsolationError):
            copilot.run_agent(self.request("no_skill", mode="fixture"), StubApprovals("withhold"), runner=runner)


if __name__ == "__main__":
    unittest.main()
