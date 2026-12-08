# SPDX-License-Identifier: MIT
# SPDX-FileCopyrightText: Copyright © 2026 Dell Technologies
"""Check provider eligibility against the offline runner configuration."""

from collections import Counter
import json
from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import eval_runner  # noqa: E402


class SelectedScenarioTests(unittest.TestCase):
    def test_finalized_matrix_has_all_providers_with_safe_claude_eligibility(self):
        path = HERE.parents[1] / "benchmarks/plans/selected_scenarios.json"
        manifest = json.loads(path.read_text())
        scenarios = manifest["scenarios"]
        suites = Counter(row["suite_id"] for row in scenarios)
        self.assertEqual(manifest["selection_status"], "finalized")
        self.assertEqual((manifest["suites"], manifest["scenarios_per_suite"],
                          manifest["total_scenarios"]), (14, 3, 42))
        self.assertEqual((len(suites), set(suites.values()), len(scenarios)), (14, {3}, 42))
        self.assertEqual(len({(row["suite_id"], row["scenario_id"]) for row in scenarios}), 42)

        for row in scenarios:
            suite = row["suite_id"]
            with self.subTest(scenario=row["scenario_id"]):
                providers = row["provider_eligibility"]
                self.assertEqual(set(providers), {"codex", "claude", "copilot"})
                self.assertTrue(all(isinstance(value, str) and value for value in providers.values()))
                claude = providers["claude"]
                self.assertFalse(row["ready_to_execute"])
                if suite in eval_runner._MUTATION_CAPABLE_SUITES:
                    for requirement in ("live blocked", "mutation gate", "scenario-scoped authorization",
                                        "finalized approval policies"):
                        self.assertIn(requirement, claude)
                elif suite in eval_runner._READ_ONLY_SUITES_WITH_MUTATING_SETUP:
                    self.assertIn("read-only adapter supported", claude)
                    self.assertIn("live blocked", claude)
                    self.assertIn("mutating fixture setup", claude)
                else:
                    self.assertIn(suite, eval_runner._LIVE_READ_ONLY_SUITES)
                    for requirement in ("read-only adapter supported", "live readiness unverified",
                                        "Claude CLI and auth", "skill and no-skill", "scenario-scoped RBAC"):
                        self.assertIn(requirement, claude)
