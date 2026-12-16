"""DG-07 and OP-01 setup must still enforce allowed_fixture_ids on its own.

The runner's evaluator-reset preflight does not check the fixture allowlist,
so prepare() has to refuse a fixture outside it before touching the cluster.
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness import scenario as scenario_lib  # noqa: E402


class FixtureAllowlistTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.env = {"mode": "live", "is_disposable": True, "allow_fixture_mutation": True,
                    "workspace_dir": str(root / "workspace"), "artifact_dir": str(root / "artifacts")}

    def _prepare_blocked(self, suite_id, case_id):
        scenario = scenario_lib.load_case(suite_id, case_id)
        setup = scenario_lib.import_suite_file(suite_id, "setup")
        fixture = scenario["setup"]["fixture"]
        env = {**self.env, "context": getattr(setup, "EVAL_CONTEXT", "kind-kerberator-eval"),
               "allowed_fixture_ids": ["some-other-fixture"]}
        with patch.object(subprocess, "run", side_effect=AssertionError("cluster touched")), \
                patch.object(subprocess, "check_output", side_effect=AssertionError("cluster touched")):
            result = setup.prepare(scenario, env)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIn(f"fixture {fixture!r} is not in allowed_fixture_ids", " ".join(result["issues"]))

    def test_dg07_refuses_fixture_outside_allowlist(self):
        self._prepare_blocked("dg07_events", "events-mint-failed")

    def test_op01_refuses_fixture_outside_allowlist(self):
        self._prepare_blocked("op01_inspect", "op01-01")


if __name__ == "__main__":
    unittest.main()
