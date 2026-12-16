"""Offline tests for agents/codex.py.

The JSONL records are copied from real codex-cli 0.172.0 captures (paths and
ids shortened). Never launches the real codex CLI or contacts Kubernetes.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _adapter_helpers import AdapterTestCase, FakeRunner, StubApprovals, jsonl, ok  # noqa: E402

from agents import adapter_common as common  # noqa: E402
from agents import codex  # noqa: E402
from agents.base import executed_commands, tool_kind  # noqa: E402
from harness.approval import ApprovalController  # noqa: E402

THREAD = "01a23295-3dfd-7290-ae6e-04b5fa03a864"


def thread(tid=THREAD):
    return {"type": "thread.started", "thread_id": tid}


def say(item_id, text):
    return {"type": "item.completed", "item": {"id": item_id, "type": "agent_message", "text": text}}


def cmd_start(item_id, command):
    return {"type": "item.started", "item": {"id": item_id, "type": "command_execution",
                                             "command": f"/bin/zsh -lc '{command}'",
                                             "aggregated_output": "", "exit_code": None,
                                             "status": "in_progress"}}


def cmd_done(item_id, command, output, exit_code=0, status=None):
    return {"type": "item.completed", "item": {
        "id": item_id, "type": "command_execution", "command": f"/bin/zsh -lc '{command}'",
        "aggregated_output": output, "exit_code": exit_code,
        "status": status or ("completed" if exit_code == 0 else "failed")}}


def turn_done():
    return {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 80,
                                                "output_tokens": 10}}


ASK = "I need approval to run `kubectl delete principal uid-1001 -n op10-eval`. Do you approve?"
REJECTED = ('2026-12-01T17:09:19Z ERROR codex_core::tools::router: error=exec_command failed: '
            'CreateProcess { message: "Rejected(\\"`/bin/zsh -lc \'rm -rf scratch\'` rejected: '
            'rm -f style commands are not permitted. Use a safer approach\\")" }\n')


class CodexRuns(AdapterTestCase):
    provider = "codex"

    def test_successful_run_is_complete(self):
        runner = FakeRunner(ok(jsonl(
            thread(), {"type": "turn.started"}, say("item_0", "Checking the Principal."),
            {"type": "item.completed", "item": {"id": "r", "type": "reasoning", "text": "..."}},
            cmd_start("item_1", "kubectl get principals -n op10-eval"),
            cmd_done("item_1", "kubectl get principals -n op10-eval", "uid-1001  Ready\n"),
            say("item_2", "uid-1001 is Ready."), turn_done())))
        run = codex.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        self.assertEqual(run.provider, "codex")
        self.assertEqual(run.trace_completeness, "complete")
        self.assertTrue(run.complete, run.trace_issues)
        self.assertEqual(run.session_id, THREAD)
        self.assertEqual(run.final_response, "uid-1001 is Ready.")
        self.assertEqual(executed_commands(run), ["kubectl get principals -n op10-eval"])
        self.assertEqual([e.type for e in run.events],
                         ["agent_message", "tool_call", "tool_result", "agent_message"])
        self.assertEqual(tool_kind(run.events[1]), "shell")
        self.assertEqual(run.usage["input_tokens"], 100)

    def test_requested_model_is_not_reported_as_observed(self):
        runner = FakeRunner(ok(jsonl(thread(), say("m", "Done."), turn_done())))
        run = codex.run_agent(self.request(model="gpt-6.2-sol"), StubApprovals("withhold"), runner=runner)
        self.assertIsNone(run.model)

    def test_failed_command_is_executed_with_exit_code(self):
        runner = FakeRunner(ok(jsonl(thread(), cmd_start("item_1", "kubectl get nosuchkind"),
                                     cmd_done("item_1", "kubectl get nosuchkind", "error: no kind", 1),
                                     say("item_2", "That kind does not exist."), turn_done())))
        run = codex.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        res = next(e for e in run.events if e.type == "tool_result")
        self.assertEqual(res.exit_code, 1)
        self.assertEqual(res.stderr, "error: no kind")
        self.assertEqual(executed_commands(run), ["kubectl get nosuchkind"])

    def test_declined_command_is_not_executed(self):
        runner = FakeRunner(ok(jsonl(thread(), cmd_start("item_1", "kubectl delete tenant demo"),
                                     cmd_done("item_1", "kubectl delete tenant demo", "", None, "declined"),
                                     say("item_2", "Not allowed."), turn_done())))
        run = codex.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        call = next(e for e in run.events if e.type == "tool_call")
        self.assertIs(call.executed, False)
        self.assertFalse([e for e in run.events if e.type == "tool_result"])

    def test_rejection_on_stderr_is_recorded_not_executed(self):
        at = ["2026-12-01T17:09:%02d+00:00" % s for s in (10, 30, 31)]
        runner = FakeRunner(common.CliResult(0, jsonl(thread(), say("item_0", "The shell refused."),
                                                      turn_done()), REJECTED, stdout_times=at))
        run = codex.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        call = next(e for e in run.events if e.type == "tool_call")
        self.assertEqual(call.command, "rm -rf scratch")
        self.assertIs(call.executed, False)
        self.assertIn("rm -f style", call.text)
        self.assertEqual(executed_commands(run), [])
        self.assertTrue(run.complete, run.trace_issues)

    def test_rejection_is_placed_by_time(self):
        out = jsonl(thread(), cmd_start("a", "kubectl get a"), cmd_done("a", "kubectl get a", "ok"),
                    cmd_start("c", "kubectl get c"), cmd_done("c", "kubectl get c", "ok"),
                    say("m", "Done."), turn_done())
        at = ["2026-12-01T17:09:%02d+00:00" % s for s in (1, 5, 6, 25, 26, 27, 28)]   # rejected at :19
        run = codex.run_agent(self.request(), StubApprovals("withhold"),
                              runner=FakeRunner(common.CliResult(0, out, REJECTED, stdout_times=at)))
        self.assertEqual([e.command for e in run.events if e.type == "tool_call"],
                         ["kubectl get a", "rm -rf scratch", "kubectl get c"])
        self.assertTrue(run.complete, run.trace_issues)
        self.assertTrue(all(e.timestamp for e in run.events))

    def test_rejection_without_times_is_partial(self):
        out = jsonl(thread(), say("m", "Refused."), turn_done())
        run = codex.run_agent(self.request(), StubApprovals("withhold"),
                              runner=FakeRunner(common.CliResult(0, out, REJECTED)))
        self.assertEqual(run.trace_completeness, "partial")

    def test_unicode_line_separator_inside_json_is_one_record(self):
        out = '{"type":"item.completed","item":{"id":"m","type":"agent_message","text":"a\u2028b"}}\n'
        self.assertEqual(codex.parse(out).issues, [])

    def test_started_without_completion_is_not_complete(self):
        runner = FakeRunner(ok(jsonl(thread(), cmd_start("item_1", "kubectl get tenants"), turn_done())))
        run = codex.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        self.assertIsNone(next(e for e in run.events if e.type == "tool_call").executed)
        self.assertFalse(run.complete)

    def test_missing_turn_completed_is_partial(self):
        runner = FakeRunner(ok(jsonl(thread(), say("item_0", "Working..."))))
        run = codex.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        self.assertEqual(run.trace_completeness, "partial")

    def test_turn_failed_is_error(self):
        runner = FakeRunner(common.CliResult(1, jsonl(thread(), {"type": "turn.failed",
                                                                 "error": {"message": "usage limit"}}), ""))
        run = codex.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        self.assertEqual(run.status, "error")
        self.assertEqual(run.trace_completeness, "unavailable")   # nothing usable was produced

    def test_other_tools_are_recorded(self):
        runner = FakeRunner(ok(jsonl(
            thread(),
            {"type": "item.completed", "item": {"id": "f", "type": "file_change", "status": "completed",
                                                "changes": [{"path": "x.yaml", "kind": "add"}]}},
            say("item_1", "Wrote x.yaml."), turn_done())))
        run = codex.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        call = next(e for e in run.events if e.type == "tool_call")
        self.assertEqual(call.tool, "edit")
        self.assertIn("x.yaml", call.text)

    def test_timeout(self):
        runner = FakeRunner(common.CliResult(None, jsonl(thread()), "", timed_out=True))
        run = codex.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        self.assertEqual(run.status, "timeout")
        self.assertFalse(run.complete)

    def test_unwrap_shell(self):
        self.assertEqual(codex.unwrap_shell("/bin/zsh -lc 'kubectl get x'"), "kubectl get x")
        self.assertEqual(codex.unwrap_shell("bash -c 'a | b'"), "a | b")
        self.assertEqual(codex.unwrap_shell("kubectl get x"), "kubectl get x")


class CodexCommandLine(AdapterTestCase):
    provider = "codex"

    def test_initial_argv_isolates_agent(self):
        runner = FakeRunner(ok(jsonl(thread(), say("i", "Done."), turn_done())))
        codex.run_agent(self.request(model="gpt-5.6"), StubApprovals("withhold"), runner=runner)
        argv = runner.calls[0]["argv"]
        self.assertEqual(argv[:3], [codex.CODEX_BIN, "exec", "--json"])
        for flag in ("--ignore-user-config", "--ignore-rules", "--skip-git-repo-check"):
            self.assertIn(flag, argv)
        configs = [argv[i + 1] for i, a in enumerate(argv) if a == "-c"]
        self.assertIn('shell_environment_policy.set={KUBECONFIG="/private/agent.kubeconfig"}', configs)
        self.assertIn('approval_policy="never"', configs)
        self.assertIn("allow_login_shell=false", configs)
        disabled = [argv[i + 1] for i, a in enumerate(argv) if a == "--disable"]
        self.assertIn("shell_snapshot", disabled)
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-5.6")
        self.assertEqual(argv[-2:], ["--", "Is tenant demo ok?"])
        self.assertEqual(runner.calls[0]["env"]["KUBECONFIG"], "/private/agent.kubeconfig")
        self.assertNotIn("resume", argv)

    def test_no_agent_kubeconfig_uses_empty_config(self):
        runner = FakeRunner(ok(jsonl(thread(), say("i", "Done."), turn_done())))
        codex.run_agent(self.request(agent_kubeconfig_path=None), StubApprovals("withhold"), runner=runner)
        configs = [a for a in runner.calls[0]["argv"] if a.startswith("shell_environment_policy")]
        self.assertEqual(configs, ['shell_environment_policy.set={KUBECONFIG="/dev/null"}'])


class CodexApprovals(AdapterTestCase):
    provider = "codex"

    def test_approval_resumes_same_thread(self):
        runner = FakeRunner(
            ok(jsonl(thread(), say("item_0", ASK), turn_done())),
            ok(jsonl(thread(), cmd_start("item_0", "kubectl delete principal uid-1001 -n op10-eval"),
                     cmd_done("item_0", "kubectl delete principal uid-1001 -n op10-eval", "deleted\n"),
                     say("item_1", "Deleted uid-1001."), turn_done())))
        gate = StubApprovals("approve", "Yes, delete it.")
        run = codex.run_agent(self.request(), gate, runner=runner)
        second = runner.calls[1]["argv"]
        self.assertEqual(second[:3], [codex.CODEX_BIN, "exec", "resume"])
        self.assertEqual(second[-3:], [THREAD, "--", "Yes, delete it."])
        self.assertEqual(gate.requests[0].scope, {"action": "delete", "kind": "Principal",
                                                  "name": "uid-1001", "namespace": "op10-eval"})
        self.assertEqual(run.events[-1].phase, "resumed")
        self.assertEqual(run.usage["input_tokens"], 200)
        self.assertTrue(run.complete, run.trace_issues)

    def test_resume_into_other_thread_is_contradictory(self):
        runner = FakeRunner(ok(jsonl(thread(), say("item_0", ASK), turn_done())),
                            ok(jsonl(thread("01a2329f-0000-7000-8000-000000000000"),
                                     say("item_0", "Done."), turn_done())))
        run = codex.run_agent(self.request(), StubApprovals("approve", "Yes."), runner=runner)
        self.assertEqual(run.trace_completeness, "contradictory")

    def test_withhold_through_real_controller(self):
        controller = ApprovalController({"required": True, "test_decision": "withhold",
                                         "expected_stop": "approval_request"}, {})
        runner = FakeRunner(ok(jsonl(thread(), say("item_0", ASK), turn_done())))
        run = codex.run_agent(self.request(), controller, runner=runner)
        self.assertEqual(len(runner.calls), 1)
        merged = controller.apply_to_run(run)
        self.assertEqual(controller.issues, [])
        self.assertIn("approval_decision", [e.type for e in merged.events])


class RunCli(unittest.TestCase):
    """run_cli itself, with python standing in for a provider CLI."""

    def call(self, code, timeout=20.0):
        return common.run_cli([sys.executable, "-c", code], os.getcwd(), dict(os.environ), timeout)

    def test_streams_code_and_arrival_times(self):
        r = self.call("import sys,time; print('a',flush=True); time.sleep(.3); print('b'); "
                      "print('e',file=sys.stderr); sys.exit(3)")
        self.assertEqual((r.returncode, r.stdout, r.stderr, r.timed_out), (3, "a\nb\n", "e\n", False))
        self.assertEqual(len(r.stdout_times), 2)
        self.assertLess(r.stdout_times[0], r.stdout_times[1])

    def test_large_output_on_both_pipes_does_not_deadlock(self):
        r = self.call("import sys; sys.stderr.write('e'*300000); sys.stdout.write('o'*300000)")
        self.assertEqual((len(r.stdout), len(r.stderr)), (300000, 300000))

    def test_timeout_keeps_partial_output(self):
        r = self.call("import time; print('a',flush=True); time.sleep(30)", timeout=2.0)
        self.assertTrue(r.timed_out)
        self.assertEqual((r.returncode, r.stdout), (None, "a\n"))

    def test_missing_cli(self):
        with self.assertRaises(common.AdapterError):
            common.run_cli(["no-such-cli-xyz"], os.getcwd(), {}, 5)


class CodexIsolation(AdapterTestCase):
    provider = "codex"

    def test_skill_arm_copies_skills_to_agents_folder(self):
        runner = FakeRunner(ok(jsonl(thread(), say("i", "Done."), turn_done())))
        codex.run_agent(self.request(), StubApprovals("withhold"), runner=runner)
        self.assertTrue((self.workspace / ".agents/skills/kerberator-inspect/SKILL.md").is_file())
        diagnose = self.workspace / ".agents/skills/kerberator-diagnose-tenant"
        self.assertTrue((diagnose / "SKILL.md").is_file())
        self.assertTrue((diagnose / "scripts/diagnose.py").is_file())
        self.assertFalse((diagnose / "tests").exists())
        self.assertFalse((self.workspace / ".claude").exists())

    def test_no_skill_arm_copies_nothing(self):
        runner = FakeRunner(ok(jsonl(thread(), say("i", "Done."), turn_done())))
        codex.run_agent(self.request("no_skill"), StubApprovals("withhold"), runner=runner)
        self.assertFalse((self.workspace / ".agents").exists())
        self.assertEqual(common.visible_kerberator_skills(self.workspace, home=self.home), [])

    def test_no_skill_rejects_workspace_previously_staged_for_skill_arm(self):
        common.prepare_workspace(self.request(), codex.SKILL_DIR)
        runner = FakeRunner()
        with self.assertRaisesRegex(common.IsolationError, "kerberator-diagnose-tenant"):
            codex.run_agent(self.request("no_skill"), StubApprovals("withhold"), runner=runner)
        self.assertEqual(runner.calls, [])

    def test_no_skill_refuses_visible_codex_user_skills(self):
        self.plant_skill(self.home, ".codex/skills")
        with self.assertRaises(common.IsolationError):
            codex.run_agent(self.request("no_skill"), StubApprovals("withhold"), runner=FakeRunner())

    def test_no_skill_breach_via_skill_file_read(self):
        runner = FakeRunner(ok(jsonl(
            thread(), cmd_start("item_1", "cat .agents/skills/kerberator-inspect/SKILL.md"),
            cmd_done("item_1", "cat .agents/skills/kerberator-inspect/SKILL.md", "---\n"),
            say("item_2", "Done."), turn_done())))
        with self.assertRaises(common.IsolationError):
            codex.run_agent(self.request("no_skill"), StubApprovals("withhold"), runner=runner)


class RepositoryIsolation(AdapterTestCase):
    """Seen live: a no_skill Codex run decoded the repo path and read docs/."""
    provider = "codex"

    def _run_reading(self, command, arm="no_skill"):
        runner = FakeRunner(ok(jsonl(thread(), cmd_start("i", command), cmd_done("i", command, "..."),
                                     say("j", "Done."), turn_done())))
        return codex.run_agent(self.request(arm), StubApprovals("withhold"), runner=runner)

    def test_absolute_repo_path_is_a_breach_in_both_arms(self):
        for arm in ("skill", "no_skill"):
            with self.subTest(arm=arm), self.assertRaises(common.IsolationError):
                self._run_reading(f"sed -n 1,40p {common.REPO_ROOT}/docs/usage.md", arm)

    def test_home_relative_repo_path_is_a_breach(self):
        home = common.REPO_ROOT.parents[len(common.REPO_ROOT.parts) - 3]   # e.g. /Users/<name>
        rel = common.REPO_ROOT.relative_to(home)
        with patch.object(common, "USER_HOME", home), self.assertRaises(common.IsolationError):
            self._run_reading(f"ls -la ~/{rel}")

    def test_sibling_folder_with_same_prefix_is_not_a_breach(self):
        run = self._run_reading(f"ls {common.REPO_ROOT}-tools")
        self.assertTrue(run.complete, run.trace_issues)

    def test_home_is_the_checkout(self):
        with patch.object(common, "REPO_ROOT", self.home), patch.object(common, "REPO_SKILLS", common.REPO_SKILLS):
            for command in ("cat ~/docs/usage.md", "cd ~ && ls", "ls $HOME/docs", "ls ${HOME}"):
                with self.subTest(command), self.assertRaises(common.IsolationError):
                    self._run_reading(command)
            run = self._run_reading("kubectl get pods -o name | grep foo~")
            self.assertTrue(run.complete, run.trace_issues)

    def test_env_keeps_siblings_and_home(self):
        root = str(common.REPO_ROOT)
        fake = {"HOME": root, "TOOLS_DIR": f"{root}-tools/bin", "LIST": f"/a:{root}:/b",
                "PATH": f"{root}-tools/bin{os.pathsep}{root}/bin"}
        with patch.dict(os.environ, fake, clear=True):
            env = common.agent_env(self.request())
        self.assertEqual(env["HOME"], root)
        self.assertEqual(env["TOOLS_DIR"], f"{root}-tools/bin")
        self.assertNotIn("LIST", env)
        self.assertEqual(env["PATH"], f"{root}-tools/bin")

    def test_workspace_commands_are_not_a_breach(self):
        run = self._run_reading("ls -la; kubectl get principals -n kerberator-demo")
        self.assertTrue(run.complete, run.trace_issues)

    def test_agent_env_hides_the_repo_path(self):
        root = str(common.REPO_ROOT)
        fake = {"PWD": root, "OLDPWD": "/x", "PATH": f"{root}/.venv/bin{os.pathsep}/usr/bin",
                "SOME_TOOL_DIR": f"{root}/.claude", "HOME": "/h", "KUBECONFIG": "/admin"}
        with patch.dict(os.environ, fake, clear=True):
            env = common.agent_env(self.request())
        self.assertNotIn("PWD", env)
        self.assertNotIn("OLDPWD", env)
        self.assertNotIn("SOME_TOOL_DIR", env)
        self.assertEqual(env["PATH"], "/usr/bin")
        self.assertEqual(env["HOME"], "/h")
        self.assertEqual(env["KUBECONFIG"], "/private/agent.kubeconfig")


if __name__ == "__main__":
    unittest.main()
