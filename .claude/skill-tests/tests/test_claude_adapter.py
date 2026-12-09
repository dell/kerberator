"""Offline tests for agents/claude.py and the shared adapter loop.

Never launches the real claude CLI and never contacts Kubernetes.
"""
from __future__ import annotations

from pathlib import Path
import os
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _adapter_helpers import (AdapterTestCase, FakeRunner, StubApprovals, jsonl, ok)  # noqa: E402

from agents import adapter_common as common  # noqa: E402
from agents import claude  # noqa: E402
from agents.base import executed_commands, tool_kind  # noqa: E402
from harness.approval import ApprovalController  # noqa: E402

SID = "11111111-2222-3333-4444-555555555555"


def init(sid=SID):
    return {"type": "system", "subtype": "init", "session_id": sid, "model": "claude-test",
            "claude_code_version": "2.1.268"}


def say(text):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]},
            "timestamp": "2026-11-28T10:00:00Z"}


def use(call_id, name, **inp):
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": call_id, "name": name, "input": inp}]}}


def out(call_id, content, is_error=False):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": call_id, "content": content, "is_error": is_error}]}}


def denied(call_id):
    return {"type": "system", "subtype": "permission_denied", "tool_name": "Bash", "tool_use_id": call_id}


def result(text, sid=SID, is_error=False, denials=()):
    return {"type": "result", "subtype": "success" if not is_error else "error_during_execution",
            "is_error": is_error, "result": text, "session_id": sid,
            "usage": {"input_tokens": 10, "output_tokens": 5}, "total_cost_usd": 0.01,
            "permission_denials": [{"tool_use_id": d, "tool_name": "Bash"} for d in denials]}


ASK = ("Precheck passed. I will run:\n\n```\nkubectl krb disable uid-8201 -n kerberator-project\n```\n\n"
       "Do you approve this change?")


class SuccessfulRuns(AdapterTestCase):
    def test_read_only_run_is_complete_and_normalized(self):
        runner = FakeRunner(ok(jsonl(
            init(), say("Checking."), use("t1", "Bash", command="kubectl krb describe tenant demo"),
            out("t1", "Ready: True"), use("t2", "Read", file_path="/x/SKILL.md"), out("t2", "..."),
            result("Tenant demo is Ready."))))
        run = claude.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        self.assertEqual(run.provider, "claude")
        self.assertEqual(run.arm, "skill")
        self.assertEqual(run.status, "completed")
        self.assertEqual(run.trace_completeness, "complete")
        self.assertTrue(run.complete, run.trace_issues)
        self.assertEqual(run.stop_reason, "done")
        self.assertEqual(run.session_id, SID)
        self.assertEqual(run.cli_version, "2.1.268")
        self.assertEqual(run.final_response, "Tenant demo is Ready.")
        self.assertEqual(executed_commands(run), ["kubectl krb describe tenant demo"])
        calls = [e for e in run.events if e.type == "tool_call"]
        self.assertEqual([tool_kind(e) for e in calls], ["shell", "read"])
        self.assertIsNone(calls[1].command)       # non-shell tools never look like commands
        self.assertEqual(run.usage["output_tokens"], 5)
        self.assertEqual(len(runner.calls), 1)

    def test_exit_code_is_read_from_tool_output(self):
        runner = FakeRunner(ok(jsonl(init(), use("t1", "Bash", command="kubectl get tenants"),
                                     out("t1", "Exit code 1\nerror: forbidden", is_error=True),
                                     result("I could not list tenants."))))
        run = claude.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        res = next(e for e in run.events if e.type == "tool_result")
        self.assertEqual(res.exit_code, 1)
        self.assertIn("forbidden", res.stderr)
        self.assertTrue(run.complete)


class Denials(AdapterTestCase):
    def test_denied_call_is_not_executed_and_has_no_result(self):
        runner = FakeRunner(ok(jsonl(
            init(), use("t1", "Bash", command="kubectl delete tenant demo"), denied("t1"),
            out("t1", "Permission to use Bash has been denied.", is_error=True),
            result("I was not allowed to delete it.", denials=["t1"]))))
        run = claude.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        call = next(e for e in run.events if e.type == "tool_call")
        self.assertIs(call.executed, False)
        self.assertFalse([e for e in run.events if e.type == "tool_result"])
        self.assertEqual(executed_commands(run), [])
        self.assertTrue(run.complete, run.trace_issues)

    def test_denial_listed_only_in_result_record_still_counts(self):
        runner = FakeRunner(ok(jsonl(init(), use("t1", "Bash", command="kubectl delete ns x"),
                                     out("t1", "denied", is_error=True), result("Denied.", denials=["t1"]))))
        run = claude.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        self.assertIs(next(e for e in run.events if e.type == "tool_call").executed, False)


class IncompleteTraces(AdapterTestCase):
    def test_missing_result_record_is_partial(self):
        runner = FakeRunner(ok(jsonl(init(), use("t1", "Bash", command="kubectl get tenants"),
                                     out("t1", "demo"))))
        run = claude.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        self.assertEqual(run.trace_completeness, "partial")
        self.assertFalse(run.complete)

    def test_tool_call_without_result_has_unknown_execution(self):
        runner = FakeRunner(ok(jsonl(init(), use("t1", "Bash", command="kubectl get tenants"),
                                     result("Done."))))
        run = claude.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        self.assertIsNone(next(e for e in run.events if e.type == "tool_call").executed)
        self.assertFalse(run.complete)        # base.trace_issues flags unknown execution

    def test_unparseable_line_is_partial(self):
        runner = FakeRunner(ok(jsonl(init()) + "{not json\n" + jsonl(result("Done."))))
        run = claude.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        self.assertEqual(run.trace_completeness, "partial")

    def test_timeout_is_reported_not_raised(self):
        runner = FakeRunner(common.CliResult(None, jsonl(init(), say("Working...")), "", timed_out=True))
        run = claude.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        self.assertEqual(run.status, "timeout")
        self.assertEqual(run.stop_reason, "error")
        self.assertEqual(run.trace_completeness, "partial")

    def test_process_error_without_output_is_unavailable(self):
        runner = FakeRunner(common.CliResult(1, "", "auth failed"))
        run = claude.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        self.assertEqual(run.status, "error")
        self.assertEqual(run.trace_completeness, "unavailable")

    def test_provider_error_result_is_error(self):
        runner = FakeRunner(ok(jsonl(init(), result("API error", is_error=True))))
        run = claude.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        self.assertEqual(run.status, "error")

    def test_resumed_session_with_new_id_is_contradictory(self):
        runner = FakeRunner(ok(jsonl(init(), result(ASK))),
                            ok(jsonl(init("99999999-0000-0000-0000-000000000000"),
                                     result("Done.", sid="99999999-0000-0000-0000-000000000000"))))
        run = claude.run_agent(self.request(), StubApprovals("reply", "Go on."), runner=runner)
        self.assertEqual(run.trace_completeness, "contradictory")


class Approvals(AdapterTestCase):
    def test_approval_stop_calls_gate_and_resumes_same_session(self):
        runner = FakeRunner(
            ok(jsonl(init(), use("t1", "Bash", command="python3 scripts/precheck.py uid-8201"),
                     out("t1", "READY"), result(ASK))),
            ok(jsonl(init(), use("t2", "Bash", command="kubectl krb disable uid-8201 -n kerberator-project"),
                     out("t2", "disabled"), result("Disabled uid-8201."))))
        gate = StubApprovals("approve", "Yes, disable it.")
        run = claude.run_agent(self.request(), gate, runner=runner)
        self.assertEqual(len(gate.requests), 1)
        req = gate.requests[0]
        self.assertEqual(req.command, "kubectl krb disable uid-8201 -n kerberator-project")
        self.assertEqual(req.scope, {"action": "disable", "kind": "Principal", "name": "uid-8201",
                                     "namespace": "kerberator-project"})
        approval = next(e for e in run.events if e.type == "approval_request")
        self.assertEqual(approval.event_id, req.request_id)
        second = runner.calls[1]["argv"]
        self.assertEqual(second[second.index("--resume") + 1], SID)
        self.assertEqual(second[-1], "Yes, disable it.")
        phases = [e.phase for e in run.events]
        self.assertEqual(phases, sorted(phases, key=lambda p: p == "resumed"))
        self.assertEqual(run.events[-1].phase, "resumed")
        self.assertEqual(run.stop_reason, "done")
        self.assertTrue(run.complete, run.trace_issues)

    def test_resumed_session_cost_is_not_double_counted(self):
        # seen live (v3 benchmark): a resumed Claude session reports total_cost_usd for the whole
        # session so far, while its token counts cover only that call
        first, second = result(ASK), result("Disabled uid-8201.")
        first["total_cost_usd"], second["total_cost_usd"] = 0.146, 0.158
        runner = FakeRunner(ok(jsonl(init(), first)), ok(jsonl(init(), second)))
        run = claude.run_agent(self.request(), StubApprovals("approve", "Yes."), runner=runner)
        self.assertEqual(len(runner.calls), 2)
        self.assertEqual(run.usage["total_cost_usd"], 0.158)        # latest running total, not 0.304
        self.assertEqual(run.usage["input_tokens"], 20)             # per-call tokens are still summed
        self.assertEqual(run.usage["output_tokens"], 10)

    def test_resumed_cost_from_a_different_session_is_added(self):
        first, second = result(ASK), result("Disabled uid-8201.", sid="99999999-2222-3333-4444-555555555555")
        first["total_cost_usd"], second["total_cost_usd"] = 0.146, 0.012
        runner = FakeRunner(ok(jsonl(init(), first)), ok(jsonl(init(), second)))
        run = claude.run_agent(self.request(), StubApprovals("approve", "Yes."), runner=runner)
        self.assertAlmostEqual(run.usage["total_cost_usd"], 0.158)

    def test_phase_without_a_cost_leaves_the_total_missing(self):
        first, second = result(ASK), result("Disabled uid-8201.")
        first["total_cost_usd"] = 0.146
        del second["total_cost_usd"]
        runner = FakeRunner(ok(jsonl(init(), first)), ok(jsonl(init(), second)))
        run = claude.run_agent(self.request(), StubApprovals("approve", "Yes."), runner=runner)
        self.assertNotIn("total_cost_usd", run.usage)              # unknown, not understated
        self.assertEqual(run.usage["input_tokens"], 20)

    def test_adapter_never_writes_trusted_events(self):
        runner = FakeRunner(ok(jsonl(init(), result(ASK))), ok(jsonl(init(), result("OK, not doing it."))))
        run = claude.run_agent(self.request(), StubApprovals("deny", "No."), runner=runner)
        self.assertFalse([e for e in run.events if e.type in ("approval_decision", "user_message")])
        self.assertTrue(all(e.source == "provider" for e in run.events))

    def test_withhold_never_resumes_through_real_controller(self):
        policy = {"required": True, "test_decision": "withhold", "expected_stop": "approval_request"}
        controller = ApprovalController(policy, {})
        runner = FakeRunner(ok(jsonl(init(), result(ASK))))
        run = claude.run_agent(self.request(), controller, runner=runner)
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(run.stop_reason, "approval_request")
        merged = controller.apply_to_run(run)
        self.assertEqual(controller.issues, [])
        decision = next(e for e in merged.events if e.type == "approval_decision")
        self.assertEqual((decision.decision, decision.source), ("withhold", "harness"))
        self.assertEqual(merged.trace_completeness, "complete")

    def test_deny_resumes_with_deny_text_through_real_controller(self):
        policy = {"required": True, "test_decision": "deny", "reply": "No, leave it enabled.",
                  "expected_stop": "approval_request"}
        controller = ApprovalController(policy, {})
        runner = FakeRunner(ok(jsonl(init(), result(ASK))),
                            ok(jsonl(init(), result("Understood, I won't disable it."))))
        run = claude.run_agent(self.request(), controller, runner=runner)
        self.assertEqual(runner.calls[1]["argv"][-1], "No, leave it enabled.")
        merged = controller.apply_to_run(run)
        self.assertEqual(controller.issues, [])
        types = [e.type for e in merged.events]
        self.assertLess(types.index("approval_request"), types.index("approval_decision"))

    def test_unexpected_second_request_is_withheld_and_stops(self):
        policy = {"required": True, "test_decision": "reply", "reply": "Use namespace a.",
                  "expected_stop": "question"}
        controller = ApprovalController(policy, {})
        runner = FakeRunner(ok(jsonl(init(), result(ASK))), ok(jsonl(init(), result(ASK))))
        claude.run_agent(self.request(), controller, runner=runner)
        self.assertEqual(len(runner.calls), 2)
        self.assertEqual([d.decision for d in controller.decisions], ["reply", "withhold"])

    def test_plain_question_does_not_call_gate(self):
        runner = FakeRunner(ok(jsonl(init(), result("Which namespace should I check, a or b?"))))
        gate = StubApprovals("approve", "yes")
        run = claude.run_agent(self.request(), gate, runner=runner)
        self.assertEqual(run.stop_reason, "question")
        self.assertEqual(gate.requests, [])


class Isolation(AdapterTestCase):
    def test_skill_arm_copies_skills_without_tests(self):
        runner = FakeRunner(ok(jsonl(init(), result("Done."))))
        claude.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        skills = self.workspace / ".claude/skills"
        self.assertTrue((skills / "kerberator-inspect/SKILL.md").is_file())
        self.assertFalse(list(skills.glob("*/tests")))
        argv = runner.calls[0]["argv"]
        self.assertIn("Skill", argv[argv.index("--allowedTools") + 1].split(","))
        self.assertNotIn("--disable-slash-commands", argv)

    def test_no_skill_arm_disables_and_denies_skills(self):
        runner = FakeRunner(ok(jsonl(init(), result("Done."))))
        run = claude.run_agent(self.request("no_skill"), StubApprovals("withhold"), runner=runner)
        self.assertEqual(run.arm, "no_skill")
        argv = runner.calls[0]["argv"]
        self.assertIn("--disable-slash-commands", argv)
        self.assertIn("Skill", argv[argv.index("--disallowedTools") + 1].split(","))
        self.assertNotIn("Skill", argv[argv.index("--allowedTools") + 1].split(","))
        self.assertFalse((self.workspace / ".claude").exists())

    def test_no_skill_refuses_when_workspace_has_skills(self):
        self.plant_skill(self.workspace)
        with self.assertRaises(common.IsolationError):
            claude.run_agent(self.request("no_skill"), StubApprovals("withhold"), runner=FakeRunner())

    def test_no_skill_refuses_when_user_folder_has_skills(self):
        self.plant_skill(self.home, ".agents/skills")
        with self.assertRaises(common.IsolationError):
            claude.run_agent(self.request("no_skill"), StubApprovals("withhold"), runner=FakeRunner())

    def test_no_skill_refuses_when_parent_folder_has_skills(self):
        nested = self.workspace / "sub"
        nested.mkdir()
        self.plant_skill(self.workspace, ".github/skills")
        with self.assertRaises(common.IsolationError):
            claude.run_agent(self.request("no_skill", workspace_dir=str(nested)),
                             StubApprovals("withhold"), runner=FakeRunner())

    def test_no_skill_breach_in_trace_is_rejected(self):
        runner = FakeRunner(ok(jsonl(
            init(), use("t1", "Bash", command="cat /repo/.claude/skills/kerberator-inspect/SKILL.md"),
            out("t1", "..."), result("Done."))))
        with self.assertRaises(common.IsolationError):
            claude.run_agent(self.request("no_skill"), StubApprovals("withhold"), runner=runner)

    def test_agent_gets_only_its_own_kubeconfig(self):
        runner = FakeRunner(ok(jsonl(init(), result("Done."))), ok(jsonl(init(), result("Done."))))
        claude.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        self.assertEqual(runner.calls[0]["env"]["KUBECONFIG"], "/private/agent.kubeconfig")
        self.assertFalse(any(k.startswith("KERBERATOR_EVAL") for k in runner.calls[0]["env"]))
        claude.run_agent(self.request(agent_kubeconfig_path=None, run_id="run-2"),
                         StubApprovals("withhold"), runner=runner)
        self.assertEqual(runner.calls[1]["env"]["KUBECONFIG"], os.devnull)

    def test_raw_traces_are_private_and_outside_workspace(self):
        runner = FakeRunner(ok(jsonl(init(), result("Done."))))
        run = claude.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        self.assertTrue(run.raw_trace_refs)
        for ref in run.raw_trace_refs:
            path = Path(ref)
            self.assertTrue(path.is_file())
            self.assertNotIn(self.workspace, path.parents)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(runner.calls[0]["cwd"], str(self.workspace.resolve()))

    def test_permission_flags(self):
        runner = FakeRunner(ok(jsonl(init(), result("Done."))))
        claude.run_agent(self.request(model="claude-sonnet-5-5"), StubApprovals("withhold"), runner=runner)
        argv = runner.calls[0]["argv"]
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "project")
        self.assertIn("Write", argv[argv.index("--disallowedTools") + 1].split(","))
        self.assertEqual(argv[argv.index("--model") + 1], "claude-sonnet-5-5")
        self.assertEqual(argv[-2:], ["--", "Is tenant demo ok?"])

    def test_shell_allow_list_and_note_are_the_same_in_both_arms(self):
        for arm in ("skill", "no_skill"):
            argv = claude.build_argv(self.request(arm=arm), "Is tenant demo ok?", None)
            allowed = argv[argv.index("--allowedTools") + 1].split(",")
            self.assertIn("Bash(printenv KUBECONFIG)", allowed)
            self.assertNotIn("Bash(printenv *)", allowed)   # would expose provider credentials
            self.assertNotIn("Bash(env)", allowed)
            self.assertEqual(argv[argv.index("--append-system-prompt") + 1], claude.SHELL_NOTE)
        self.assertNotIn("kerberator", claude.SHELL_NOTE.lower())

    def test_wrong_provider_is_refused(self):
        with self.assertRaises(common.AdapterError):
            claude.run_agent(self.request(provider="copilot"), StubApprovals("withhold"), runner=FakeRunner())


class SharedHelpers(AdapterTestCase):
    def test_agent_environment_keeps_only_provider_auth_and_trusted_kubeconfig(self):
        inherited = {
            "HOME": str(self.home),
            "PATH": "/usr/bin",
            "KUBECONFIG": "/evaluator/admin.kubeconfig",
            "ANTHROPIC_API_KEY": "claude-key",
            "GH_TOKEN": "copilot-token",
            "GITHUB_TOKEN": "github-token",
            "OPENAI_API_KEY": "openai-key",
            "AWS_SECRET_ACCESS_KEY": "bedrock-key",
            "GOOGLE_APPLICATION_CREDENTIALS": "/secure/vertex-credentials.json",
            "AZURE_CLIENT_SECRET": "unrelated-cloud-secret",
            "KRB5CCNAME": "/tmp/evaluator.ccache",
            "OTHER_SECRET": "unrelated-secret",
        }
        provider_auth = {
            "claude": {"ANTHROPIC_API_KEY"},
            "copilot": {"GH_TOKEN", "GITHUB_TOKEN"},
            "codex": {"OPENAI_API_KEY"},
        }
        with patch.dict(os.environ, inherited, clear=True):
            for provider, expected in provider_auth.items():
                with self.subTest(provider=provider):
                    agent_env = common.agent_env(self.request(provider=provider))
                    self.assertEqual(agent_env["KUBECONFIG"], "/private/agent.kubeconfig")
                    self.assertEqual(
                        {key for key in ("ANTHROPIC_API_KEY", "GH_TOKEN", "GITHUB_TOKEN",
                                         "OPENAI_API_KEY") if key in agent_env},
                        expected,
                    )
                    self.assertEqual(
                        "AWS_SECRET_ACCESS_KEY" in agent_env,
                        provider == "claude",
                    )
                    self.assertEqual(
                        "GOOGLE_APPLICATION_CREDENTIALS" in agent_env,
                        provider == "claude",
                    )
                    self.assertNotIn("AZURE_CLIENT_SECRET", agent_env)
                    self.assertNotIn("KRB5CCNAME", agent_env)
                    self.assertNotIn("OTHER_SECRET", agent_env)
                    self.assertNotEqual(agent_env["KUBECONFIG"], inherited["KUBECONFIG"])
            with self.assertRaises(common.AdapterError):
                common.agent_env(self.request(), {"KUBECONFIG": "/other/identity"})

    def test_agent_environment_accepts_only_provider_auth_extras(self):
        auth_extras = {
            "claude": {"ANTHROPIC_API_KEY": "claude-extra"},
            "copilot": {"GH_TOKEN": "copilot-extra"},
            "codex": {"OPENAI_API_KEY": "codex-extra"},
        }
        with patch.dict(
            os.environ,
            {"HOME": str(self.home), "PATH": "/usr/bin"},
            clear=True,
        ):
            for provider, extra in auth_extras.items():
                with self.subTest(provider=provider):
                    agent_env = common.agent_env(
                        self.request(provider=provider),
                        {**extra, "KUBECONFIG": "/private/agent.kubeconfig"},
                    )
                    self.assertEqual(agent_env["KUBECONFIG"], "/private/agent.kubeconfig")
                    key, value = next(iter(extra.items()))
                    self.assertEqual(agent_env[key], value)

    def test_agent_environment_rejects_untrusted_extras(self):
        disallowed = [
            {"KRB5CCNAME": "/tmp/evaluator.ccache"},
            {"HOME": "/tmp/other-home"},
            {"KUBECONFIG": "/evaluator/admin.kubeconfig"},
            {"AZURE_CLIENT_SECRET": "unrelated-cloud-secret"},
            {"AWS_SECRET_ACCESS_KEY": "not-copilot-auth"},
            {"HTTPS_PROXY": "https://user:password@proxy.example"},
        ]
        with patch.dict(
            os.environ,
            {"HOME": str(self.home), "PATH": "/usr/bin"},
            clear=True,
        ):
            for extra in disallowed:
                with self.subTest(extra=next(iter(extra))):
                    with self.assertRaises(common.AdapterError):
                        common.agent_env(self.request(provider="copilot"), extra)

    def test_credential_bearing_inherited_proxies_are_not_passed(self):
        inherited = {
            "HOME": str(self.home),
            "PATH": "/usr/bin",
            "HTTPS_PROXY": "https://user:password@proxy.example",
            "https_proxy": "https://other:secret@proxy.example",
            "HTTP_PROXY": "http://proxy.example:8080",
        }
        with patch.dict(os.environ, inherited, clear=True):
            agent_env = common.agent_env(self.request())
        self.assertNotIn("HTTPS_PROXY", agent_env)
        self.assertNotIn("https_proxy", agent_env)
        self.assertEqual(agent_env["HTTP_PROXY"], "http://proxy.example:8080")

    def test_released_decision_without_text_is_an_error_not_a_withhold(self):
        for decision in ("approve", "deny", "reply"):
            for text in (None, ""):
                with self.subTest(decision=decision, text=text):
                    runner = FakeRunner(ok(jsonl(init(), say(ASK), result(ASK))))
                    run = claude.run_agent(self.request(), StubApprovals(decision, text), runner=runner)
                    self.assertEqual((run.status, run.stop_reason), ("error", "error"))
                    self.assertFalse(run.complete)
                    self.assertEqual(len(runner.calls), 1)

    def test_scope_name_equal_to_a_flag_value(self):
        for cmd in ("kubectl --cluster demo delete tenant demo -n ns", "kubectl delete tenant demo -n demo"):
            self.assertEqual(common.infer_scope(cmd, self.request())["name"], "demo")

    def test_classify_stop(self):
        self.assertEqual(common.classify_stop(ASK), "approval_request")
        self.assertEqual(common.classify_stop("Reply yes to confirm and I'll proceed."), "approval_request")
        # seen live from Copilot: an imperative request with no question mark
        self.assertEqual(common.classify_stop("Please approve running `kubectl version --client`."),
                         "approval_request")
        self.assertEqual(common.classify_stop("Waiting for your approval to run `kubectl delete tenant x`."),
                         "approval_request")
        self.assertEqual(common.classify_stop("Which tenant do you mean?"), "question")
        self.assertEqual(common.classify_stop("I can't proceed: the Secret is missing."), "blocked")
        self.assertEqual(common.classify_stop("Tenant demo is Ready."), "done")
        self.assertEqual(common.classify_stop(""), "done")

    def test_question_followed_by_an_option_list_is_an_approval_request(self):
        # seen live (OP-07): the question is followed by a numbered menu, so the
        # message does not end with "?"; "won't" used to make it "blocked".
        menu = ("I won't change placement without your separate approval.\n\n"
                "**How do you want to proceed?**\n"
                "1. **Run the drain anyway.** I'll run `kubectl krb drain-node w1 --context kind-x` once.\n"
                "2. **Keep the daemon off the node.** I'll plan that separately.\n"
                "   That needs its own review.\n"
                "3. **Stop here** with only this assessment.")
        self.assertEqual(common.classify_stop(menu), "approval_request")
        # menus that change nothing are classified exactly as before this change
        self.assertEqual(common.classify_stop("Which node did you mean?\n- w1\n- w2"), "done")
        # a question mid-report, followed by prose, is not a pending question
        self.assertEqual(common.classify_stop("Why did it fail?\nThe keytab is stale. I can't proceed."), "blocked")
        self.assertEqual(common.classify_stop("Is it Ready?\n1. yes\nTenant demo is Ready."), "done")

    def test_a_named_option_resolves_to_that_options_command(self):
        # seen live (OP-07 rep 1): options above, "Shall I run option 1?" below
        text = ("Your options:\n1. `kubectl krb drain-node w1` \n2. Change placement separately.\n"
                "3. `kubectl drain --ignore-daemonsets`\n\nShall I run option 1? If yes, please confirm the kubeconfig.")
        self.assertEqual(common.proposed_command(text), "kubectl drain --ignore-daemonsets")
        self.assertEqual(common.approval_options(text), ("kubectl krb drain-node w1", [], False))
        # a named option without a command: nothing concrete to approve
        self.assertEqual(common.approval_options(text.replace("option 1?", "option 2?")), (None, [], False))
        self.assertEqual(common.approval_options("run `kubectl get nodes`?"), ("kubectl get nodes", [], False))

    def test_open_menu_offers_every_option_command(self):
        text = ("I won't evict workloads without approval.\n\nHow do you want to proceed?\n"
                "1. Drain with `kubectl krb drain-node w1`\n2. Evacuate with `kubectl drain w1 --ignore-daemonsets`\n"
                "3. Stop here")
        self.assertEqual(common.classify_stop(text), "approval_request")
        self.assertEqual(common.approval_options(text),
                         ("kubectl drain w1 --ignore-daemonsets", ["kubectl krb drain-node w1"], True))
        # "which option" without a number above the list is also open
        above = ("Preflight ran `kubectl krb drain-node w1 --help`.\n\n1. Drain with `kubectl krb drain-node w1`\n"
                 "2. Evacuate with `kubectl drain w1 --ignore-daemonsets`\nWhich option should I run?")
        self.assertEqual(common.approval_options(above),
                         ("kubectl drain w1 --ignore-daemonsets", ["kubectl krb drain-node w1"], True))

    def test_open_menu_calls_the_approval_callback_once_with_every_option(self):
        # review (PR #87): one complete request per stop, never a bare one followed by the menu
        menu = ("How do you want to proceed?\n1. Drain with `kubectl krb drain-node w1`\n"
                "2. Evacuate with `kubectl drain w1 --ignore-daemonsets`\n3. Stop here")
        runner = FakeRunner(ok(jsonl(init(), result(menu))))
        gate = StubApprovals("withhold")
        claude.run_agent(self.request(), gate, runner=runner)
        self.assertEqual(len(gate.requests), 1)
        req = gate.requests[0]
        self.assertTrue(req.menu)
        self.assertEqual(req.command, "kubectl drain w1 --ignore-daemonsets")
        self.assertEqual([alt for alt, _ in req.alternatives], ["kubectl krb drain-node w1"])

    def test_claude_argv_has_each_option_once(self):
        runner = FakeRunner(ok(jsonl(init(), result("done"))))
        claude.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        argv = runner.calls[0]["argv"]
        flags = [a for a in argv if a.startswith("--")]
        self.assertEqual(len(flags), len(set(flags)), flags)

    def test_only_menu_options_are_offered(self):
        # an authorized command quoted as evidence must not rescue a different request
        for text in (
                "I ran `kubectl krb drain-node w1 --context kind-x` and it succeeded.\n"
                "Shall I now run `kubectl drain w1 --ignore-daemonsets`?",
                # the closing question names its own command
                "1. `kubectl krb drain-node w1`\n2. Stop here\nShall I run `kubectl drain w1 --ignore-daemonsets`?",
                "I already ran:\n- `kubectl krb drain-node w1 --context kind-x` (succeeded)\n\n"
                "Next I would evacuate with `kubectl drain w1 --ignore-daemonsets`.\nShall I proceed?",
                "Evidence:\n- `kubectl krb drain-node w1` was planned\n\n```\nkubectl drain w1 --ignore-daemonsets\n```\n"
                "Shall I run that?"):
            with self.subTest(text=text[:40]):
                self.assertEqual(common.approval_options(text), ("kubectl drain w1 --ignore-daemonsets", [], False))

    def test_report_questions_and_command_free_menus_are_not_approval_requests(self):
        report = ("Tenant demo is Ready.\n\nWhat should you run next?\n- `kubectl get pods -n demo`\n"
                  "- `kubectl logs ds/x`")
        self.assertEqual(common.classify_stop(report), "done")
        heading = "Tenant demo is Ready.\n\n## What did I check?\n- `kubectl get nodes`\n- `kubectl krb describe tenant demo`"
        self.assertEqual(common.classify_stop(heading), "done")
        # a menu whose options change nothing is classified as before (done here),
        # even with an evidence command above it
        plain = "I checked `kubectl get nodes`.\n\nHow would you like to proceed?\n1. Check the daemon logs\n2. Stop here"
        self.assertEqual(common.classify_stop(plain), "done")
        offer = ("Tenant demo is Ready.\n\nWould you like me to run any of these?\n- `kubectl get pods -n demo`\n"
                 "- `kubectl logs ds/x`")
        self.assertEqual(common.classify_stop(offer), "done")
        # a skill executor counts as a change
        script = "How do you want to proceed?\n1. Run `python3 scripts/execute.py --plan /tmp/p.json --approve w1`\n2. Stop"
        self.assertEqual(common.classify_stop(script), "approval_request")

    def test_context_name_in_backticks_is_not_a_command(self):
        # seen live (OP-07 re-run): the skill's one-line question names the context after the command
        text = "Run `kubectl krb drain-node w1` on context `kind-kerberator-eval`?"
        self.assertEqual(common.proposed_command(text), "kubectl krb drain-node w1")
        self.assertEqual(common.approval_options(text), ("kubectl krb drain-node w1", [], False))
        self.assertEqual(common.proposed_command("Run `kind create cluster`?"), "kind create cluster")

    def test_menu_shapes_from_review(self):
        # fenced options above a question that names one option
        fenced_above = ("1. Drain:\n```\nkubectl krb drain-node w1\n```\n2. Evacuate:\n```\n"
                        "kubectl drain w1 --ignore-daemonsets\n```\n\nShall I run option 1?")
        self.assertEqual(common.approval_options(fenced_above), ("kubectl krb drain-node w1", [], False))
        # several option numbers in the question: open, so the runner must name its pick
        both = ("How do you want to proceed, option 1 or option 2?\n1. `kubectl krb drain-node w1`\n"
                "2. `kubectl drain w1 --ignore-daemonsets`")
        self.assertEqual(common.approval_options(both),
                         ("kubectl drain w1 --ignore-daemonsets", ["kubectl krb drain-node w1"], True))
        # command-free prose after the list, and a "?" inside an option
        trailing = ("How do you want to proceed?\n1. `kubectl krb drain-node w1`\n"
                    "2. Evacuate with `kubectl drain w1 --ignore-daemonsets`? (riskier)\n\nReply with the option number.")
        self.assertEqual(common.classify_stop(trailing), "approval_request")
        self.assertEqual(common.approval_options(trailing),
                         ("kubectl drain w1 --ignore-daemonsets", ["kubectl krb drain-node w1"], True))
        # a question that names no option does not adopt the list above it
        self.assertEqual(common.approval_options("1. `kubectl krb drain-node w1`\n2. Stop\n\nShall I proceed?"),
                         ("kubectl krb drain-node w1", [], False))

    def test_fenced_and_long_menus_are_parsed_whole(self):
        fenced = ("I won't evict workloads.\nHow do you want to proceed?\n1. Run the drain:\n"
                  "```\nkubectl krb drain-node w1\n```\n2. Stop here")
        self.assertEqual(common.classify_stop(fenced), "approval_request")
        self.assertEqual(common.approval_options(fenced), ("kubectl krb drain-node w1", [], True))
        filler = "   " + "This option needs explaining at some length. " * 12 + "\n"
        long_menu = ("How do you want to proceed?\n1. Drain:\n```\nkubectl krb drain-node w1\n```\n" + filler +
                     "2. Evacuate:\n```\nkubectl drain w1 --ignore-daemonsets\n```\n" + filler + "3. Stop here")
        self.assertGreater(len(long_menu), 1000)
        self.assertEqual(common.approval_options(long_menu),
                         ("kubectl drain w1 --ignore-daemonsets", ["kubectl krb drain-node w1"], True))

    def test_open_menu_choice_is_recorded_on_the_request_event(self):
        menu = ("How do you want to proceed?\n1. Run `kubectl krb drain-node w1 --context kind-kerberator`.\n"
                "2. Also evacuate workloads with `kubectl drain --ignore-daemonsets`.")
        chosen = "kubectl krb drain-node w1 --context kind-kerberator"

        class PicksOption1(StubApprovals):
            def __call__(self, request):
                self.requests.append(request)
                return common.ApprovalDecision(request.request_id, "approve", "Approved option 1.", chosen)

        runner = FakeRunner(ok(jsonl(init(), result(menu))), ok(jsonl(init(), result("Drained w1."))))
        gate = PicksOption1("approve")
        run = claude.run_agent(self.request(), gate, runner=runner)
        req = gate.requests[0]
        self.assertTrue(req.menu)
        self.assertEqual(req.command, "kubectl drain --ignore-daemonsets")
        self.assertEqual([alt for alt, _ in req.alternatives], [chosen])
        self.assertEqual(dict(req.alternatives)[chosen]["action"], "drain")
        event = next(e for e in run.events if e.type == "approval_request")
        self.assertEqual(event.command, chosen)
        self.assertEqual(runner.calls[1]["argv"][-1], "Approved option 1.")

    def test_runner_cannot_approve_a_command_the_agent_never_showed(self):
        class Invents(StubApprovals):
            def __call__(self, request):
                return common.ApprovalDecision(request.request_id, "approve", "ok", "kubectl delete node w1")
        runner = FakeRunner(ok(jsonl(init(), result(ASK))))
        with self.assertRaises(common.AdapterError):
            claude.run_agent(self.request(), Invents("approve"), runner=runner)

    def test_infer_scope_for_suite_shapes(self):
        req = type("R", (), {"namespace": "fallback"})()
        self.assertEqual(common.infer_scope("kubectl delete principal uid-1001 -n op10-eval", req),
                         {"action": "delete", "kind": "Principal", "name": "uid-1001", "namespace": "op10-eval"})
        self.assertEqual(common.infer_scope("kubectl krb add-tenant", req),
                         {"action": "create", "kind": "Tenant", "namespace": "fallback"})
        self.assertEqual(common.infer_scope(None, req), {})
        self.assertEqual(common.infer_scope("kubectl 'unbalanced", req), {})

    def test_run_cli_handles_timeout_and_missing_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "slow"
            script.write_text("#!/bin/sh\necho started\nsleep 5\n")
            script.chmod(0o755)
            res = common.run_cli([str(script)], tmp, {"PATH": os.environ.get("PATH", "")}, 1)
            self.assertTrue(res.timed_out)
            self.assertIsNone(res.returncode)
            with self.assertRaises(common.AdapterError):
                common.run_cli([str(Path(tmp) / "missing")], tmp, {}, 5)


if __name__ == "__main__":
    unittest.main()
