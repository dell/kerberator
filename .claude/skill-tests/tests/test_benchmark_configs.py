"""The checked-in benchmark configs load, name real cases and stay live-eligible (offline)."""
from __future__ import annotations

import importlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

SKILL_TESTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_TESTS))

from benchmark_runner import BenchmarkConfig  # noqa: E402
import eval_runner  # noqa: E402

CONFIGS = SKILL_TESTS / "benchmarks" / "configs"
# The model plan agreed by the team: a stronger Claude model on Claude Code,
# a cheaper Claude model on Copilot, and Codex's standard OpenAI model.
EXPECTED_MODELS = {
    "claude": "claude-opus-5-5",
    "copilot": "claude-haiku-5.5",
    "codex": "gpt-6.2-sol",
}
# Copilot has no live config: the runner refuses live Copilot runs for now.
LIVE_PROVIDERS = ("claude", "codex")
# Mirrors the read-only live policy in #79 until it lands on this branch;
# test_live_cases_pass_the_runner_policy checks against the runner itself
# once eval_runner defines it.
LIVE_SUITES = {
    "dg01_kerberator_diagnose_tenant",
    "dg02_auth_failure",
    "dg08_operator_health",
    "op08_validate_config",
}
LIVE_ONLY_FIXTURE_EXCLUDED = "ambiguous_kubernetes_context"


def load(kind: str, provider: str) -> BenchmarkConfig:
    path = CONFIGS / kind / f"{provider}.json"
    return BenchmarkConfig.from_dict(json.loads(path.read_text(encoding="utf-8")))


def suite_cases() -> dict[str, list[dict]]:
    return {
        path.parent.name: json.loads(path.read_text(encoding="utf-8"))["cases"]
        for path in sorted((SKILL_TESTS / "suites").glob("*/evals.json"))
    }


class FullConfigTests(unittest.TestCase):
    """configs/full: every case, planning only."""

    def test_one_config_per_agent_with_the_planned_model(self):
        self.assertEqual(sorted(p.name for p in (CONFIGS / "full").glob("*.json")),
                         sorted(f"{p}.json" for p in EXPECTED_MODELS))
        for provider, model in EXPECTED_MODELS.items():
            config = load("full", provider)
            self.assertEqual(config.provider, provider)
            self.assertEqual(config.model, model)
            self.assertEqual(config.arms, ("skill", "no_skill"))
            self.assertEqual(config.execution_mode, "plan")

    def test_lists_every_case_of_every_suite(self):
        expected = {s: tuple(c["case_id"] for c in cases) for s, cases in suite_cases().items()}
        for provider in EXPECTED_MODELS:
            with self.subTest(provider=provider):
                self.assertEqual(dict(load("full", provider).suite_cases), expected)

    def test_trial_count_fits_the_limit(self):
        for provider in EXPECTED_MODELS:
            config = load("full", provider)
            self.assertLessEqual(config.trial_count, config.max_trials)


class LiveConfigTests(unittest.TestCase):
    """configs/live: only cases the runner will actually execute live."""

    def test_live_configs_only_for_agents_allowed_live(self):
        self.assertEqual(sorted(p.name for p in (CONFIGS / "live").glob("*.json")),
                         sorted(f"{p}.json" for p in LIVE_PROVIDERS))
        for provider in LIVE_PROVIDERS:
            config = load("live", provider)
            self.assertEqual(config.provider, provider)
            self.assertEqual(config.model, EXPECTED_MODELS[provider])
            self.assertEqual(config.execution_mode, "live")
            self.assertEqual(config.trials_per_arm, 2)

    def test_live_agents_run_the_same_cases(self):
        cases = {p: dict(load("live", p).suite_cases) for p in LIVE_PROVIDERS}
        self.assertEqual(cases["claude"], cases["codex"])

    def test_live_cases_are_every_eligible_case(self):
        expected = {
            suite: tuple(c["case_id"] for c in cases
                         if (c.get("setup") or {}).get("fixture") != LIVE_ONLY_FIXTURE_EXCLUDED)
            for suite, cases in suite_cases().items() if suite in LIVE_SUITES
        }
        for provider in LIVE_PROVIDERS:
            with self.subTest(provider=provider):
                self.assertEqual(dict(load("live", provider).suite_cases), expected)

    def test_live_cases_pass_the_runner_policy(self):
        read_only = getattr(eval_runner, "_LIVE_READ_ONLY_SUITES", None)
        if read_only is None:
            self.skipTest("eval_runner has no live eligibility policy on this branch yet (#79)")
        mutating_setup = getattr(eval_runner, "_READ_ONLY_SUITES_WITH_MUTATING_SETUP", frozenset())
        mutation_capable = getattr(eval_runner, "_MUTATION_CAPABLE_SUITES", frozenset())
        for provider in LIVE_PROVIDERS:
            for suite in load("live", provider).suite_cases:
                with self.subTest(provider=provider, suite=suite):
                    self.assertIn(suite, read_only)
                    self.assertNotIn(suite, mutating_setup)
                    self.assertNotIn(suite, mutation_capable)

    def test_trial_count_fits_the_limit(self):
        for provider in LIVE_PROVIDERS:
            config = load("live", provider)
            self.assertEqual(config.trial_count,
                             sum(len(c) for c in config.suite_cases.values()) * 2 * 2)
            self.assertLessEqual(config.trial_count, config.max_trials)


class ModelPropagationTests(unittest.TestCase):
    """Each config's model reaches the agent CLI's command line."""

    def test_adapter_passes_the_configured_model(self):
        flag = {"claude": "--model", "copilot": "--model", "codex": "-m"}
        for provider, model in EXPECTED_MODELS.items():
            with self.subTest(provider=provider):
                adapter = importlib.import_module(f"agents.{provider}")
                request = SimpleNamespace(
                    model=load("full", provider).model, skill_access=True,
                    agent_kubeconfig_path=None, run_id="test-run",
                )
                argv = adapter.build_argv(request, "prompt", None)
                index = argv.index(flag[provider])
                self.assertEqual(argv[index + 1], model)


if __name__ == "__main__":
    unittest.main()
