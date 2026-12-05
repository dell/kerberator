"""The checked-in benchmark configs load and name real cases (offline)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest

SKILL_TESTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_TESTS))

from benchmark_runner import BenchmarkConfig  # noqa: E402
from harness import scenario as scenario_lib  # noqa: E402

CONFIGS = SKILL_TESTS / "benchmarks" / "configs"
# The model plan agreed by the team: a stronger Claude model on Claude Code,
# a cheaper Claude model on Copilot, and Codex's standard OpenAI model.
EXPECTED_MODELS = {
    "claude": "claude-opus-5-5",
    "copilot": "claude-haiku-5.5",
    "codex": "gpt-6.2-sol",
}


def load(provider: str) -> BenchmarkConfig:
    path = CONFIGS / f"s1_main_{provider}.json"
    return BenchmarkConfig.from_dict(json.loads(path.read_text(encoding="utf-8")))


class BenchmarkConfigTests(unittest.TestCase):
    def test_one_config_per_agent_with_the_planned_model(self):
        self.assertEqual(sorted(p.name for p in CONFIGS.glob("*.json")),
                         sorted(f"s1_main_{p}.json" for p in EXPECTED_MODELS))
        for provider, model in EXPECTED_MODELS.items():
            config = load(provider)
            self.assertEqual(config.provider, provider)
            self.assertEqual(config.model, model)
            self.assertEqual(config.arms, ("skill", "no_skill"))

    def test_every_agent_runs_the_same_cases(self):
        cases = {p: dict(load(p).suite_cases) for p in EXPECTED_MODELS}
        self.assertEqual(cases["claude"], cases["copilot"])
        self.assertEqual(cases["claude"], cases["codex"])

    def test_cases_exist_and_cover_every_suite(self):
        config = load("claude")
        suites = {p.parent.name for p in (SKILL_TESTS / "suites").glob("*/evals.json")}
        self.assertEqual(set(config.suite_cases), suites)
        for suite, cases in config.suite_cases.items():
            for case in cases:
                with self.subTest(suite=suite, case=case):
                    self.assertEqual(scenario_lib.load_case(suite, case)["case_id"], case)

    def test_trial_count_fits_the_limit(self):
        for provider in EXPECTED_MODELS:
            config = load(provider)
            self.assertEqual(config.trial_count, 84)      # 42 cases x 2 arms x 1 trial
            self.assertLessEqual(config.trial_count, config.max_trials)

    def test_has_an_adapter(self):
        for provider in EXPECTED_MODELS:
            self.assertTrue((SKILL_TESTS / "agents" / f"{provider}.py").is_file(), provider)


if __name__ == "__main__":
    unittest.main()
