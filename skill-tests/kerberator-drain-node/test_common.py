"""Unit tests for the drain-node scripts' kubectl command building.

Run: python3 -m unittest discover -s skill-tests/kerberator-drain-node
"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "skills" / "kerberator-drain-node" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from common import krb  # noqa: E402

# A stand-in kubectl that behaves like the real one on plugin calls: any flag
# before the plugin name is an error. Every invocation is logged.
FAKE_KUBECTL = r"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_KUBECTL_LOG"], "a") as f:
    f.write(json.dumps(args) + "\n")
if "krb" in args:
    if args[0] != "krb":
        sys.stderr.write("Error: flags cannot be placed before plugin name: " + args[0] + "\n")
        sys.exit(1)
    print("node/" + args[2] + " cordoned=true")
    sys.exit(0)
if args[-2:] == ["-o", "name"]:          # config get-contexts -o name
    print("kind-test")
    sys.exit(0)
if "can-i" in args:
    print("yes")
    sys.exit(0)
if "node" in args:
    print(json.dumps({"metadata": {"name": "w1", "uid": "u1"}, "spec": {},
                      "status": {"conditions": [{"type": "Ready", "status": "True"}]}}))
    sys.exit(0)
print(json.dumps({"items": []}))
"""


class KrbTests(unittest.TestCase):
    def test_flags_follow_the_plugin_name(self):
        self.assertEqual(krb("ctx", "/kc", "drain-node", "n1", "--uncordon"),
                         ["kubectl", "krb", "drain-node", "n1", "--uncordon",
                          "--kubeconfig", "/kc", "--context", "ctx"])

    def test_unset_context_and_kubeconfig_are_omitted(self):
        self.assertEqual(krb(None, None, "drain-node", "--help"),
                         ["kubectl", "krb", "drain-node", "--help"])


class ScriptTests(unittest.TestCase):
    """preflight.py and execute.py against a kubectl that rejects flags before plugins."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        kubectl = d / "kubectl"
        kubectl.write_text(FAKE_KUBECTL)
        kubectl.chmod(kubectl.stat().st_mode | stat.S_IEXEC)
        self.log = d / "calls.jsonl"
        self.plan = d / "plan.json"
        self.env = {**os.environ, "PATH": f"{d}{os.pathsep}{os.environ['PATH']}",
                    "FAKE_KUBECTL_LOG": str(self.log)}
        self.env.pop("OP07_SKIP_PLUGIN_CHECK", None)

    def tearDown(self):
        self.tmp.cleanup()

    def script(self, name, *args):
        return subprocess.run([sys.executable, str(SCRIPTS / name), *args],
                              capture_output=True, text=True, env=self.env, timeout=30)

    def krb_calls(self):
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [c for c in calls if "krb" in c]

    def test_preflight_then_execute_with_pinned_context_and_kubeconfig(self):
        r = self.script("preflight.py", "--mode", "drain", "--node", "w1", "--context", "kind-test",
                        "--kubeconfig", "/kc", "--out", str(self.plan))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)["status"], "READY")
        r = self.script("execute.py", "--plan", str(self.plan), "--approve", "w1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)["status"], "EXECUTED")
        self.assertEqual(self.krb_calls(), [
            ["krb", "drain-node", "--help", "--kubeconfig", "/kc", "--context", "kind-test"],
            ["krb", "drain-node", "w1", "--kubeconfig", "/kc", "--context", "kind-test"],
        ])


if __name__ == "__main__":
    unittest.main()
