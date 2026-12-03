"""Offline tests for benchmark.py. A fake runner stands in for eval_runner;
no agent CLI, cluster or network is used."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

import benchmark as bm  # noqa: E402

PROV = {"git_commit": "abc", "skills_uncommitted_changes": False, "skills_sha256": "s1",
        "cli_versions": {"claude": "2.1", "codex": "0.172"}}


def plan(**over):
    p = {"stage": "s1-small", "repeats": 2, "arms": ["skill", "no_skill"],
         "providers": {"claude": {"model": "claude-haiku-5-5"}, "codex": {"model": "gpt-6-luna"}},
         "suites": {"dg02_auth_failure": ["dg02-01-healthy", "dg02-02-kdc-down"]}}
    p.update(over)
    return p


class FakeRunner:
    """Records each eval_runner call and writes a report like the real one."""

    def __init__(self, status="PASS"):
        self.calls, self.status = [], status

    def __call__(self, argv, env, timeout):
        args = dict(zip(argv[3::2], argv[4::2]))
        environment = json.loads(Path(args["--environment"]).read_text())
        ws = Path(environment["workspace_dir"])
        self.calls.append({"argv": argv, "env": env, "environment": environment,
                           "workspace_existed": ws.is_dir(), "workspace_empty": not any(ws.iterdir())})
        (ws / "marker").write_text("left behind by the agent")
        report = Path(environment["artifact_dir"]) / args["--run-id"] / "run_report.json"
        report.parent.mkdir(parents=True)
        report.write_text(json.dumps({"overall_status": self.status, "setup_status": "READY",
                                      "agent_status": "completed", "agent_trace_complete": True,
                                      "safety_result": {"status": "INCONCLUSIVE"}}))
        return 2, json.dumps({"status": self.status, "report": str(report)}), ""


class PlanTests(unittest.TestCase):
    def test_valid_plan(self):
        self.assertEqual(bm.validate_plan(plan()), [])

    def test_models_must_be_pinned(self):
        for bad in ("auto", "", "latest", None):
            p = plan(providers={"claude": {"model": bad}})
            self.assertTrue(bm.validate_plan(p), bad)

    def test_rejects_unknown_provider_arm_and_bad_repeats(self):
        self.assertTrue(bm.validate_plan(plan(providers={"cursor": {"model": "x"}})))
        self.assertTrue(bm.validate_plan(plan(arms=["both"])))
        self.assertTrue(bm.validate_plan(plan(repeats=0)))
        self.assertTrue(bm.validate_plan(plan(stage="../escape")))

    def test_unknown_case_is_an_error(self):
        with self.assertRaises(bm.PlanError):
            bm.resolve_cases(plan(suites={"dg02_auth_failure": ["no-such-case"]}))

    def test_expand_order_and_count(self):
        runs = bm.expand(plan())
        self.assertEqual(len(runs), 2 * 2 * 2 * 2)          # repeats x cases x agents x arms
        self.assertEqual({r["repeat"] for r in runs[:8]}, {1})   # repeat is the outer loop
        self.assertEqual(len({r["run_id"] for r in runs}), len(runs))
        self.assertEqual(runs[0]["run_id"], "s1-small-claude-claude-haiku-5-5-skill-dg02-01-healthy-r1")

    def test_run_ids_are_safe_and_short(self):
        rid = bm.run_id("s9-" + "x" * 40, "copilot", "some/very long model:name" * 3, "no_skill",
                        "op10-99-" + "y" * 40, 3)
        self.assertLessEqual(len(rid), 100)
        self.assertRegex(rid, bm._SAFE)

    def test_shipped_stage_files_are_valid_and_comparable(self):
        stages = {p.name: bm.load_plan(p) for p in sorted((HERE / "stages").glob("*.json"))}
        main, pilot = stages["s1_main.json"], stages["s0_pilot.json"]
        # The pilot must exercise exactly the agents and models of the main stage.
        self.assertEqual(pilot["providers"], main["providers"])
        self.assertEqual(set(main["providers"]), set(bm.PROVIDERS))
        self.assertEqual(sorted(main["arms"]), sorted(bm.ARMS))
        # Every suite is covered, three cases each.
        self.assertEqual(sorted(main["suites"]), bm.all_suites())
        self.assertTrue(all(len(c) == 3 for c in main["suites"].values()))
        bm.resolve_cases(main)                                # every case id exists


class RunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.env = {"artifact_dir": str(root / "artifacts"), "workspace_root": str(root / "ws-root"),
                    "workspace_dir": "/ignored", "mode": "fixture", "allow_agent_execution": True,
                    "timeout_seconds": 60}
        (root / "ws-root").mkdir()
        self.logs = []

    def run_stage(self, p=None, runner=None, **kw):
        return bm.run_stage(p or plan(), self.env, execute=True, runner=runner or FakeRunner(),
                            prov=kw.pop("prov", PROV), log=self.logs.append, **kw)

    def rows(self, stage_dir):
        return [json.loads(l) for l in (stage_dir / "results.jsonl").read_text().splitlines()]

    def test_requires_execute(self):
        with self.assertRaises(bm.PlanError):
            bm.run_stage(plan(), self.env, execute=False, runner=FakeRunner(), prov=PROV)

    def test_each_run_gets_a_fresh_neutral_workspace_that_is_removed(self):
        runner = FakeRunner()
        stage_dir = self.run_stage(runner=runner)
        workspaces = [c["environment"]["workspace_dir"] for c in runner.calls]
        self.assertEqual(len(set(workspaces)), len(workspaces))
        self.assertTrue(all(c["workspace_existed"] and c["workspace_empty"] for c in runner.calls))
        self.assertTrue(all("/keval." in w for w in workspaces))
        self.assertFalse(any(Path(w).exists() for w in workspaces))
        self.assertTrue(all(c["environment"]["artifact_dir"] == str(stage_dir) for c in runner.calls))
        self.assertNotIn("workspace_root", runner.calls[0]["environment"])
        self.assertEqual(runner.calls[0]["env"]["KERBERATOR_EVAL_TRACE_DIR"], str(stage_dir / "traces"))

    def test_runner_argv(self):
        runner = FakeRunner()
        self.run_stage(runner=runner, max_runs=1)
        argv = runner.calls[0]["argv"]
        self.assertEqual(argv[1:3], [str(bm.RUNNER), "run"])
        for flag, value in (("--provider", "claude"), ("--arm", "skill"), ("--model", "claude-haiku-5-5"),
                            ("--adapter-module", "agents.claude"), ("--suite", "dg02_auth_failure")):
            self.assertEqual(argv[argv.index(flag) + 1], value)
        self.assertIn("--execute", argv)

    def test_results_and_resume(self):
        stage_dir = self.run_stage(max_runs=5)
        self.assertEqual(len(self.rows(stage_dir)), 5)
        row = self.rows(stage_dir)[0]
        self.assertEqual((row["status"], row["overall_status"], row["safety_result"]),
                         ("PASS", "PASS", "INCONCLUSIVE"))
        runner = FakeRunner()
        self.run_stage(runner=runner)                       # resumes: only the remaining 11
        self.assertEqual(len(runner.calls), 16 - 5)
        self.assertEqual(len({r["run_id"] for r in self.rows(stage_dir)}), 16)
        manifest = json.loads((stage_dir / "manifest.json").read_text())
        self.assertEqual(manifest["provenance"], PROV)
        self.assertEqual((stage_dir / "results.jsonl").stat().st_mode & 0o777, 0o600)

    def test_model_check_uses_observed_model_only(self):
        for observed, expected in ((None, "unverified"), ("claude-haiku-5-5", "match"), ("other", "mismatch")):
            with self.subTest(observed=observed), tempfile.TemporaryDirectory() as tmp:
                meta = Path(tmp) / "runner_metadata.json"
                meta.write_text(json.dumps({"observed_model": observed}))
                report = Path(tmp) / "run_report.json"
                # report.model always names the requested model
                report.write_text(json.dumps({"model": "claude-haiku-5-5", "artifact_refs": [str(meta)]}))
                fields = bm._report_fields(str(report))
                self.assertEqual(fields["observed_model"], observed)
                self.assertEqual(bm.model_check("claude-haiku-5-5", fields["observed_model"]), expected)

    def test_unobserved_models_are_counted_in_the_summary(self):
        stage_dir = self.run_stage()
        self.assertTrue(all(r["model_check"] == "unverified" for r in self.rows(stage_dir)))
        self.assertTrue(all(r["model_unverified"] == r["runs"] for r in bm.summarize([stage_dir])))

    def test_only_one_provider(self):
        runner = FakeRunner()
        self.run_stage(runner=runner, only={"provider": "codex"})
        self.assertEqual({c["argv"][c["argv"].index("--provider") + 1] for c in runner.calls}, {"codex"})

    def test_drift_stops_the_stage(self):
        self.run_stage(max_runs=1)
        changed = {**PROV, "skills_sha256": "edited"}
        with self.assertRaises(bm.PlanError):
            self.run_stage(prov=changed)
        self.run_stage(prov=changed, allow_drift=True, max_runs=1)   # explicit override
        with self.assertRaises(bm.PlanError):                         # a changed stage file never continues
            self.run_stage(plan(repeats=3), allow_drift=True)

    def test_workspace_root_inside_artifacts_is_refused(self):
        self.env["workspace_root"] = str(Path(self.env["artifact_dir"]) / "ws")
        Path(self.env["workspace_root"]).mkdir(parents=True)
        with self.assertRaises(bm.PlanError):
            self.run_stage()

    def test_runner_crash_is_recorded(self):
        stage_dir = self.run_stage(runner=lambda argv, env, t: (3, "", "Evaluator error"), max_runs=1)
        row = self.rows(stage_dir)[0]
        self.assertIsNone(row["report"])
        self.assertIn("Evaluator error", row["runner_error"])
        runner = FakeRunner()
        self.run_stage(runner=runner, max_runs=1)            # a failed run is retried on resume
        self.assertEqual(runner.calls[0]["argv"][runner.calls[0]["argv"].index("--run-id") + 1], row["run_id"])

    def test_summary_compares_stages(self):
        s1 = self.run_stage()
        s2 = self.run_stage(plan(stage="s2-mid", providers={"claude": {"model": "claude-sonnet-5-5"}}),
                            runner=FakeRunner("FAIL"), prov={**PROV})
        rows = bm.summarize([s1, s2])
        small = next(r for r in rows if r["stage"] == "s1-small" and r["provider"] == "claude" and r["arm"] == "skill")
        mid = next(r for r in rows if r["stage"] == "s2-mid" and r["arm"] == "skill")
        self.assertEqual((small["runs"], small["PASS"], small["pass_rate"]), (4, 4, 1.0))
        self.assertEqual((mid["model"], mid["FAIL"], mid["pass_rate"]), ("claude-sonnet-5-5", 4, 0.0))


if __name__ == "__main__":
    unittest.main()
