"""Offline tests for evaluator KDC tools. No actual subprocess/network calls.

Run from repository root:
  python3 -m unittest discover -s .claude/skill-tests/tests -p test_manage_kdc_principals.py -v
"""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
import create_principal as create  # noqa: E402
import rekey_principal as rekey  # noqa: E402

PRINCIPAL = "svc-2004@EXAMPLE.COM"
CTX = "kubernetes-admin@kerb"
KEYTAB = b"\x05\x02fake-keytab-for-unit-tests"


def cp(argv, code=0, out=b"", err=b""):
    return subprocess.CompletedProcess(argv, code, out, err)


class FakeKdc:
    """Strict in-memory command simulation. All unrecognized calls fail."""
    def __init__(self, testcase, initial=None):
        self.t = testcase
        self.kvno = initial
        self.commands = []
        self.mutations = []
        self.exports = 0
        self.fail_export = False
        self.fail_mutation_confirmation = False
        self.mutation_timeout = False
        self.invalid_export = False
        self.bad_lookup = False
        self.preflight_fails = False
        self.context_missing = False
        self.bad_keytab = False
        self.changed_after_export = False
        self.bad_keytab_identity = False
        self.kvno_step = 1

    def __call__(self, argv, **kwargs):
        self.commands.append(argv)
        self.t.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.t.assertTrue(kwargs["capture_output"])
        self.t.assertFalse(kwargs["check"])
        self.t.assertNotIn("shell", kwargs)
        if argv[0] == "git":
            self.t.assertEqual(argv[2], str(self.t.output))
            return cp(argv, 128, err=b"fatal: not a git repository (or any of the parent directories): .git")
        if argv[0] == "klist":
            self.t.assertEqual(argv[:3], ["klist", "-k", "-t"])
            p = Path(argv[3])
            self.t.assertEqual(p.read_bytes(), KEYTAB)
            self.t.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
            kvno = self.kvno + (1 if self.bad_keytab else 0)
            principal = "svc-9999@EXAMPLE.COM" if self.bad_keytab_identity else PRINCIPAL
            return cp(argv, out=f"Keytab name: FILE:{p}\nKVNO Timestamp Principal\n {kvno} 12/03/26 10:00:00 {principal}\n".encode())
        self.t.assertEqual(argv[:5], ["kubectl", "--kubeconfig", str(self.t.kubeconfig), "--context", CTX])
        if argv[5:] == ["config", "get-contexts", "-o", "name"]:
            return cp(argv, out=b"other-context\n" if self.context_missing else f"{CTX}\n".encode())
        self.t.assertEqual(argv[5:10], ["-n", "kerberator-test-kdc", "exec", "deploy/kdc", "--"])
        remote = argv[10:]
        if remote[:3] == ["sh", "-eu", "-c"]:
            self.t.assertIn('test -w "$1"', remote[3])
            return cp(argv, code=1 if self.preflight_fails else 0)
        self.t.assertEqual(remote[:3], ["env", "LC_ALL=C", "KRB5_KDC_PROFILE=/etc/krb5kdc/kdc.conf"])
        if remote[3:7] == ["kadmin.local", "-r", "EXAMPLE.COM", "-q"]:
            query = remote[7]
            if query == f"getprinc {PRINCIPAL}":
                if self.bad_lookup:
                    return cp(argv, 1, err=b"Error from server (Forbidden)")
                if self.kvno is None:
                    return cp(argv, err=f'get_principal: Principal does not exist while retrieving "{PRINCIPAL}".\n'.encode())
                return cp(argv, out=f"Principal: {PRINCIPAL}\nNumber of keys: 2\nKey: vno {self.kvno}, aes256\nKey: vno {self.kvno}, aes128\n".encode())
            if query == f"addprinc -randkey {PRINCIPAL}":
                self.t.assertIsNone(self.kvno)
                self.mutations.append("create")
                self.kvno = 1
                return cp(argv, out=b"" if self.fail_mutation_confirmation else f'Principal "{PRINCIPAL}" created.\n'.encode())
            if query == f"cpw -randkey {PRINCIPAL}":
                self.t.assertIsNotNone(self.kvno)
                self.mutations.append("rekey")
                self.kvno += self.kvno_step
                if self.mutation_timeout:
                    raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
                return cp(argv, out=b"" if self.fail_mutation_confirmation else f'Key for "{PRINCIPAL}" randomized.\n'.encode())
        if remote[3:6] == ["sh", "-eu", "-c"]:
            self.t.assertIn('ktadd -norandkey -k $file $2', remote[6])
            self.t.assertIn('>&2', remote[6])
            self.t.assertIn('trap', remote[6])
            self.t.assertEqual(remote[7:], ["sh", create.EXPORT_ROOT, PRINCIPAL])
            self.exports += 1
            if self.fail_export:
                return cp(argv, 1, err=b"export failed")
            if self.changed_after_export:
                self.kvno += 1
            return cp(argv, out=b"not a keytab" if self.invalid_export else KEYTAB)
        self.t.fail(f"Unexpected command: {argv[:10]}")


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.kubeconfig = self.root / "kubeconfig"
        self.kubeconfig.write_text("mock only; no real credentials")
        self.kubeconfig.chmod(0o600)
        self.output = self.root / "keytabs"
        self.args = ["--principal", PRINCIPAL, "--kubeconfig", str(self.kubeconfig),
                     "--context", CTX, "--output-dir", str(self.output)]
        # Deny subprocess creation even if run_command changes implementation.
        for guard in (patch.object(subprocess, "Popen", side_effect=AssertionError("real subprocess forbidden")),
                      patch.object(create.shutil, "which", return_value="/mock/tool")):
            guard.start()
            self.addCleanup(guard.stop)

    def invoke(self, main, flags, fake, args=None):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(subprocess, "run", side_effect=fake), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = main((self.args if args is None else args) + flags)
        self.assertNotIn(KEYTAB.decode(errors="replace"), out.getvalue() + err.getvalue())
        return status, out.getvalue(), err.getvalue()

    def test_create_exports_observed_version(self):
        f = FakeKdc(self)
        rc, out, err = self.invoke(create.main, ["--approve-create"], f)
        self.assertEqual(rc, 0, err)
        result = json.loads(out)
        self.assertEqual(f.mutations, ["create"])
        self.assertEqual(f.exports, 1)
        self.assertEqual(result["current_kvno"], 1)
        self.assertFalse(result["kerberator_registration_performed"])
        dest = Path(result["keytab_path"])
        self.assertEqual(dest.name, "svc-2004-v1.keytab")
        self.assertEqual(dest.read_bytes(), KEYTAB)
        self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o700)
        self.assertFalse(list(self.output.glob(".keytab-*")))

    def test_existing_create_does_not_rekey_or_export(self):
        f = FakeKdc(self, 7)
        rc, _, err = self.invoke(create.main, ["--approve-create"], f)
        self.assertEqual(rc, 1)
        self.assertIn("already exists", err)
        self.assertEqual((f.mutations, f.exports), ([], 0))

    def test_rekey_once_and_verify(self):
        f = FakeKdc(self, 7)
        rc, out, err = self.invoke(rekey.main, ["--approve-rekey", "--expected-kvno", "7"], f)
        self.assertEqual(rc, 0, err)
        j = json.loads(out)
        self.assertEqual((j["previous_kvno"], j["current_kvno"]), (7, 8))
        self.assertEqual(f.mutations, ["rekey"])
        self.assertEqual(f.exports, 1)
        self.assertTrue((self.output / "svc-2004-v8.keytab").is_file())

    def test_stale_expected_version_blocks(self):
        f = FakeKdc(self, 7)
        rc, _, err = self.invoke(rekey.main, ["--approve-rekey", "--expected-kvno", "6"], f)
        self.assertEqual(rc, 1)
        self.assertIn("observed 7", err)
        self.assertEqual((f.mutations, f.exports), ([], 0))

    def test_missing_principal_blocks_rekey(self):
        f = FakeKdc(self)
        rc, _, _ = self.invoke(rekey.main, ["--approve-rekey", "--expected-kvno", "1"], f)
        self.assertEqual(rc, 1)
        self.assertEqual((f.mutations, f.exports), ([], 0))

    def test_export_only_never_rekeys(self):
        f = FakeKdc(self, 8)
        rc, out, err = self.invoke(rekey.main, ["--export-only", "--expected-kvno", "8"], f)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["current_kvno"], 8)
        self.assertEqual((f.mutations, f.exports), ([], 1))

    def test_inspect_requires_no_output_directory(self):
        f = FakeKdc(self, 7)
        rc, out, err = self.invoke(rekey.main, ["--inspect"], f)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["current_kvno"], 7)
        self.assertFalse(self.output.exists())
        self.assertEqual((f.mutations, f.exports), ([], 0))

    def test_failed_export_can_recover_without_rekey(self):
        f = FakeKdc(self, 7)
        f.fail_export = True
        rc, _, err = self.invoke(rekey.main, ["--approve-rekey", "--expected-kvno", "7"], f)
        self.assertEqual(rc, 1)
        self.assertIn("--export-only", err)
        self.assertEqual(f.mutations, ["rekey"])
        self.assertFalse(list(self.output.glob("*.keytab")))
        f.fail_export = False
        rc, _, err = self.invoke(rekey.main, ["--export-only", "--expected-kvno", "8"], f)
        self.assertEqual(rc, 0, err)
        self.assertEqual(f.mutations, ["rekey"])

    def test_unconfirmed_mutation_not_retried(self):
        f = FakeKdc(self, 7)
        f.fail_mutation_confirmation = True
        rc, _, err = self.invoke(rekey.main, ["--approve-rekey", "--expected-kvno", "7"], f)
        self.assertEqual(rc, 1)
        self.assertIn("not confirmed", err)
        self.assertEqual((f.mutations, f.exports), (["rekey"], 0))

    def test_timed_out_rekey_not_retried(self):
        f = FakeKdc(self, 7)
        f.mutation_timeout = True
        rc, _, err = self.invoke(rekey.main, ["--approve-rekey", "--expected-kvno", "7"], f)
        self.assertEqual(rc, 1)
        self.assertIn("timed out", err)
        self.assertIn("--export-only", err)
        self.assertEqual((f.mutations, f.exports), (["rekey"], 0))
        self.assertFalse(list(self.output.glob("*.keytab")))

    def test_invalid_binary_never_published(self):
        f = FakeKdc(self, 7)
        f.invalid_export = True
        rc, _, err = self.invoke(rekey.main, ["--export-only", "--expected-kvno", "7"], f)
        self.assertEqual(rc, 1)
        self.assertIn("invalid binary", err)
        self.assertFalse(list(self.output.glob("*.keytab")))
        self.assertFalse(f.mutations)

    def test_insecure_output_blocks_before_mutation(self):
        self.output.mkdir(mode=0o755)
        self.output.chmod(0o755)
        f = FakeKdc(self)
        rc, _, err = self.invoke(create.main, ["--approve-create"], f)
        self.assertEqual(rc, 1)
        self.assertIn("private", err)
        self.assertEqual((f.mutations, f.exports), ([], 0))

    def test_missing_kubeconfig_blocks_without_commands(self):
        self.kubeconfig.unlink()
        f = FakeKdc(self)
        rc, _, _ = self.invoke(create.main, ["--approve-create"], f)
        self.assertEqual(rc, 1)
        self.assertFalse(f.commands)

    def test_unexpected_post_rekey_version_stops(self):
        f = FakeKdc(self, 7)
        f.kvno_step = 2
        rc, _, err = self.invoke(rekey.main, ["--approve-rekey", "--expected-kvno", "7"], f)
        self.assertEqual(rc, 1)
        self.assertIn("unexpected post-rekey KVNO", err)
        self.assertEqual((f.mutations, f.exports), (["rekey"], 0))

    def test_bad_metadata_never_published(self):
        for attr in ("bad_keytab", "bad_keytab_identity", "changed_after_export"):
            with self.subTest(attr=attr):
                f = FakeKdc(self, 7)
                setattr(f, attr, True)
                rc, _, _ = self.invoke(rekey.main, ["--export-only", "--expected-kvno", "7"], f)
                self.assertEqual(rc, 1)
                self.assertFalse(list(self.output.glob("*.keytab")))
                self.assertFalse(list(self.output.glob(".keytab-*")))
                self.assertEqual(f.mutations, [])

    def test_forbidden_is_not_absent(self):
        f = FakeKdc(self)
        f.bad_lookup = True
        rc, _, _ = self.invoke(create.main, ["--approve-create"], f)
        self.assertEqual(rc, 1)
        self.assertEqual((f.mutations, f.exports), ([], 0))

    def test_missing_export_directory_blocks_before_mutation(self):
        f = FakeKdc(self, 7)
        f.preflight_fails = True
        rc, _, _ = self.invoke(rekey.main, ["--approve-rekey", "--expected-kvno", "7"], f)
        self.assertEqual(rc, 1)
        self.assertEqual((f.mutations, f.exports), ([], 0))

    def test_existing_destination_preserved(self):
        self.output.mkdir(mode=0o700)
        dest = self.output / "svc-2004-v8.keytab"
        dest.write_bytes(b"do not overwrite")
        f = FakeKdc(self, 7)
        rc, _, _ = self.invoke(rekey.main, ["--approve-rekey", "--expected-kvno", "7"], f)
        self.assertEqual(rc, 1)
        self.assertEqual(dest.read_bytes(), b"do not overwrite")
        self.assertEqual((f.mutations, f.exports), ([], 0))

    def test_missing_context_blocks(self):
        f = FakeKdc(self, 7)
        f.context_missing = True
        rc, _, _ = self.invoke(rekey.main, ["--approve-rekey", "--expected-kvno", "7"], f)
        self.assertEqual(rc, 1)
        self.assertEqual(len(f.commands), 1)

    def test_insecure_kubeconfig_blocks(self):
        self.kubeconfig.chmod(0o644)
        f = FakeKdc(self)
        rc, _, _ = self.invoke(create.main, ["--approve-create"], f)
        self.assertEqual(rc, 1)
        self.assertFalse(f.commands)

    def test_shared_principal_requires_extra_acknowledgment(self):
        f = FakeKdc(self, 7)
        args = list(self.args)
        args[1] = "svc-2001"
        rc, _, err = self.invoke(rekey.main, ["--approve-rekey", "--expected-kvno", "7"], f, args)
        self.assertEqual(rc, 1)
        self.assertIn("--allow-shared-principal", err)
        self.assertFalse(f.commands)

    def test_output_inside_repo_blocked(self):
        self.output.mkdir(mode=0o700)
        (self.root / ".git").mkdir()
        f = FakeKdc(self)
        rc, _, err = self.invoke(create.main, ["--approve-create"], f)
        self.assertEqual(rc, 1)
        self.assertIn("outside any Git", err)
        self.assertEqual((f.mutations, f.exports), ([], 0))

    def test_approval_flags_and_injected_names_rejected(self):
        f = FakeKdc(self)
        for main, flags, args in [(create.main, [], self.args),
                                  (rekey.main, ["--approve-rekey"], self.args),
                                  (create.main, ["--approve-create"], ["--principal", "svc-1;delete_principal", *self.args[2:]])]:
            with self.subTest(flags=flags), contextlib.redirect_stderr(io.StringIO()), patch.object(subprocess, "run", side_effect=f):
                with self.assertRaises(SystemExit) as exc:
                    main(args + flags)
                self.assertEqual(exc.exception.code, 2)
        self.assertFalse(f.commands)

    def test_local_lock_prevents_concurrent_process(self):
        self.output.mkdir(mode=0o700)
        with create.principal_lock(self.output, PRINCIPAL):
            with self.assertRaisesRegex(create.KdcError, "another local process"):
                with create.principal_lock(self.output, PRINCIPAL):
                    self.fail("acquired held lock")


class ParseTests(unittest.TestCase):
    def test_multiple_enctypes_and_retained_versions(self):
        p = cp([], out=f"Principal: {PRINCIPAL}\nNumber of keys: 3\nKey: vno 2, aes128\nKey: vno 7, aes256\nKey: vno 7, aes128\n".encode())
        self.assertEqual(create.parse_principal(p, PRINCIPAL), 7)

    def test_explicit_absence(self):
        self.assertIsNone(create.parse_principal(cp([], err=f'get_principal: Principal does not exist while retrieving "{PRINCIPAL}".\n'.encode()), PRINCIPAL))

    def test_ambiguous_incomplete_and_wrong_identity_never_absent(self):
        for p in [cp([], err=b"Forbidden"), cp([], err=b"Principal does not exist"),
                  cp([], out=b"Principal: svc-9999@EXAMPLE.COM\nNumber of keys: 1\nKey: vno 1, aes128\n"),
                  cp([], out=f"Principal: {PRINCIPAL}\nNumber of keys: 2\nKey: vno 1, aes128\n".encode()),
                  cp([], out=f"Principal: {PRINCIPAL}\nNumber of keys: 0\n".encode())]:
            with self.subTest(p=p), self.assertRaises(create.KdcError):
                create.parse_principal(p, PRINCIPAL)


if __name__ == "__main__":
    unittest.main(verbosity=2)
