#!/usr/bin/env python3
"""Create a KDC-only test principal and export its verified keytab.

Evaluator-side only. Uses the UW Kerberator test KDC, never registers a
Kubernetes Principal or changes a Secret. Shared helpers are imported by
rekey_principal.py. Python 3.10+, Linux/macOS, kubectl, klist, git.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

REALM = "EXAMPLE.COM"
NAMESPACE = "kerberator-test-kdc"
DEPLOYMENT = "deploy/kdc"
PROFILE = "/etc/krb5kdc/kdc.conf"
EXPORT_ROOT = "/var/lib/kerberator-kdc/export"
SHARED = {f"svc-{n}@{REALM}" for n in (2001, 2002, 2003)}
DEFAULT_OUTPUT = Path.home() / ".local/share/kerberator-eval/keytabs"


class KdcError(Exception):
    """A controlled error; messages must never include key material."""


def principal_name(value: str) -> str:
    if not re.fullmatch(r"svc-[0-9]{1,12}(?:@EXAMPLE\.COM)?", value):
        raise argparse.ArgumentTypeError("use svc-<digits> or svc-<digits>@EXAMPLE.COM")
    return value if "@" in value else f"{value}@{REALM}"


def positive_int(value: str) -> int:
    try:
        n = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if n < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return n


def common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--principal", required=True, type=principal_name)
    parser.add_argument("--kubeconfig", required=True, type=Path,
                        help="trusted evaluator kubeconfig (never agent credentials)")
    parser.add_argument("--context", required=True, help="exact context from that kubeconfig")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT,
                        help="private keytab directory outside any Git working tree")
    parser.add_argument("--timeout", type=positive_int, default=90,
                        help="per-command timeout in seconds (default 90)")
    parser.add_argument("--allow-shared-principal", action="store_true",
                        help="acknowledge extra risk for existing shared svc-2001/2002/2003")


def run_command(argv: list[str], timeout: int) -> subprocess.CompletedProcess:
    # No shell, no stdin, no TTY, no command output forwarded to terminal.
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=timeout, check=False,
                              env={**os.environ, "LC_ALL": "C"})
    except subprocess.TimeoutExpired as exc:
        raise KdcError("command timed out; outcome may be unknown; do not retry mutations") from exc
    except OSError as exc:
        raise KdcError(f"cannot execute {Path(argv[0]).name}: {exc.strerror}") from exc


def text_output(p: subprocess.CompletedProcess) -> str:
    return (p.stdout + b"\n" + p.stderr).decode("utf-8", errors="replace")


def parse_principal(p: subprocess.CompletedProcess, principal: str) -> int | None:
    """Only an explicit exact-principal not-found response means absent.

    kadmin.local -q may return zero on query errors, so exit status alone is
    insufficient. Require exact identity and complete key metadata on success.
    """
    output = text_output(p)
    identities = re.findall(r"(?m)^Principal:\s*(\S+)\s*$", output)
    missing = re.search(r'(?im)^get_principal:\s+Principal does not exist while retrieving\s+"'
                        + re.escape(principal) + r'"\.?\s*$', output)
    if missing and not identities and not re.search(r"(?m)^Key:\s*", output):
        # Reject ambiguous Kubernetes/transport errors even if stderr happens
        # to contain the expected KDC message.
        if re.search(r"(?im)^(error:|Error from server|Unable to connect|command terminated)", output):
            raise KdcError("KDC lookup failed at the Kubernetes transport layer")
        return None
    if p.returncode or identities != [principal] or missing:
        raise KdcError("cannot establish exact KDC principal identity (lookup failed or ambiguous)")
    counts = re.findall(r"(?m)^Number of keys:\s*(\d+)\s*$", output)
    versions = re.findall(r"(?m)^Key:\s*vno\s+(\d+)\s*,", output)
    if len(counts) != 1 or not versions or int(counts[0]) != len(versions):
        raise KdcError("KDC key metadata is missing, empty or incomplete")
    kvno = max(map(int, versions))
    if kvno < 1:
        raise KdcError("invalid KDC KVNO")
    return kvno


class Kdc:
    def __init__(self, args: argparse.Namespace):
        if not args.context.strip():
            raise KdcError("explicit nonempty context required")
        kc = args.kubeconfig.expanduser().resolve(strict=True)
        if not kc.is_file() or kc.stat().st_size == 0:
            raise KdcError("kubeconfig must be a nonempty regular file")
        if stat.S_IMODE(kc.stat().st_mode) & 0o077:
            raise KdcError("kubeconfig must be private: chmod 600 the trusted file")
        if not shutil.which("kubectl"):
            raise KdcError("kubectl is not available on PATH")
        self.timeout = args.timeout
        self.base = ["kubectl", "--kubeconfig", str(kc), "--context", args.context]
        p = run_command(self.base + ["config", "get-contexts", "-o", "name"], self.timeout)
        if p.returncode or args.context not in p.stdout.decode(errors="replace").splitlines():
            raise KdcError("specified context is not present in the supplied kubeconfig")
        self.exec_base = self.base + ["-n", NAMESPACE, "exec", DEPLOYMENT, "--"]

    def execute(self, *argv: str) -> subprocess.CompletedProcess:
        return run_command(self.exec_base + list(argv), self.timeout)

    def query(self, query: str) -> subprocess.CompletedProcess:
        return self.execute("env", "LC_ALL=C", f"KRB5_KDC_PROFILE={PROFILE}",
                            "kadmin.local", "-r", REALM, "-q", query)

    def inspect(self, principal: str) -> int | None:
        return parse_principal(self.query(f"getprinc {principal}"), principal)

    def preflight_export(self) -> None:
        p = self.execute("sh", "-eu", "-c",
                         'command -v kadmin.local >/dev/null; command -v mktemp >/dev/null; '
                         'command -v chmod >/dev/null; command -v cat >/dev/null; '
                         'command -v rm >/dev/null; test -d "$1"; test -w "$1"',
                         "sh", EXPORT_ROOT)
        if p.returncode:
            raise KdcError("KDC export directory/tools unavailable; no key change attempted")

    def mutate(self, operation: str, principal: str) -> None:
        queries = {"create": f"addprinc -randkey {principal}",
                   "rekey": f"cpw -randkey {principal}"}
        p = self.query(queries[operation])
        out = text_output(p)
        # MIT kadmin's confirmation text, plus subsequent independent getprinc.
        escaped = re.escape(principal)
        pattern = (rf'(?m)^Principal "{escaped}" created\.?\s*$' if operation == "create" else
                   rf'(?m)^Key for "{escaped}" randomized\.?\s*$')
        if p.returncode or not re.search(pattern, out):
            raise KdcError(f"{operation} not confirmed by KDC; state may have changed; inspect before recovery")

    def export(self, principal: str) -> bytes:
        # A fresh remote file prevents append/stale-key mistakes. Only binary
        # keytab data goes to stdout; kadmin output is kept on captured stderr.
        script = r'''umask 077
work=$(mktemp -d "$1/fixture.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
trap 'exit 1' HUP INT TERM
file="$work/export.keytab"
kadmin.local -r EXAMPLE.COM -q "ktadd -norandkey -k $file $2" >&2
test -s "$file"
chmod 600 "$file"
cat "$file"
'''
        p = self.execute("env", "LC_ALL=C", f"KRB5_KDC_PROFILE={PROFILE}",
                         "sh", "-eu", "-c", script, "sh", EXPORT_ROOT, principal)
        if p.returncode or len(p.stdout) < 2 or p.stdout[:2] not in (b"\x05\x01", b"\x05\x02"):
            raise KdcError("keytab export failed or returned invalid binary data")
        return p.stdout


def private_output(path: Path, timeout: int) -> Path:
    """Keep keytabs outside Git, require a private directory and local tools."""
    for tool in ("klist", "git"):
        if not shutil.which(tool):
            raise KdcError(f"{tool} is not available on PATH")
    path = path.expanduser()
    if path.is_symlink():
        raise KdcError("output directory cannot be a symlink")
    path = path.resolve()
    # Check ancestors for Git before creating anything. This also detects
    # worktrees (.git file). git rev-parse handles unusual Git layouts.
    if any((p / ".git").exists() or (p / ".git").is_symlink() for p in (path, *path.parents)):
        raise KdcError("keytab output must be outside any Git working tree")
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    st = path.stat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
        raise KdcError("output directory must be owned by you and private (chmod 700)")
    # Refuse if Git resolves this directory to a repository, including when
    # caller-supplied Git environment variables point at a repository.
    p = run_command(["git", "-C", str(path), "rev-parse", "--is-inside-work-tree"], timeout)
    if p.returncode == 0:
        raise KdcError("refusing output inside a Git repository")
    if b"not a git repository" not in p.stderr.lower():
        raise KdcError("could not establish that output directory is outside Git")
    return path


def keytab_path(directory: Path, principal: str, kvno: int) -> Path:
    return directory / f"{principal.split('@', 1)[0]}-v{kvno}.keytab"


def require_absent(path: Path) -> None:
    if os.path.lexists(path):
        raise KdcError(f"destination already exists: {path}; refusing overwrite")


@contextlib.contextmanager
def principal_lock(directory: Path, principal: str):
    """Cooperative local lock; does not coordinate other users/hosts/KDC tools."""
    path = directory / f".{principal.split('@', 1)[0]}.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
            raise KdcError("unsafe local lock file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise KdcError("another local process is operating on this principal") from exc
        yield
    finally:
        os.close(fd)


def verify_keytab(path: Path, principal: str, kvno: int, timeout: int) -> None:
    p = run_command(["klist", "-k", "-t", str(path)], timeout)
    if p.returncode:
        raise KdcError("klist could not read exported keytab")
    entries = []
    for line in p.stdout.decode("utf-8", errors="replace").splitlines():
        parts = line.split()
        if parts and parts[0].isdigit():
            entries.append((int(parts[0]), parts[-1]))
    if not entries or any(entry != (kvno, principal) for entry in entries):
        raise KdcError("keytab identity/KVNO mismatch or unexpected entries")


def export_verified(kdc: Kdc, principal: str, kvno: int, directory: Path) -> Path:
    dest = keytab_path(directory, principal, kvno)
    require_absent(dest)
    if kdc.inspect(principal) != kvno:
        raise KdcError("KDC KVNO changed before export; stop and inspect")
    data = kdc.export(principal)
    fd, name = tempfile.mkstemp(prefix=".keytab-", dir=directory)
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        del data
        verify_keytab(temp, principal, kvno, kdc.timeout)
        if kdc.inspect(principal) != kvno:
            raise KdcError("KDC KVNO changed during export; refusing to publish keytab")
        # Atomic no-overwrite publication: hard-link fails if destination exists.
        os.link(temp, dest)
    finally:
        temp.unlink(missing_ok=True)
    return dest


def guard_shared(args: argparse.Namespace) -> None:
    if args.principal in SHARED and not args.allow_shared_principal:
        raise KdcError("shared demo principal: explicit --allow-shared-principal required; coordinate with team")


def report(operation: str, principal: str, previous: int | None, current: int | None,
           path: Path | None = None) -> None:
    result = {"operation": operation, "principal": principal, "previous_kvno": previous,
              "current_kvno": current, "exists_in_kdc": current is not None,
              "keytab_path": str(path) if path else None,
              "keytab_metadata_verified": path is not None,
              "kerberator_registration_performed": False}
    print(json.dumps(result, indent=2))


def create(args: argparse.Namespace) -> None:
    guard_shared(args)
    kdc = Kdc(args)
    directory = private_output(args.output_dir, args.timeout)
    with principal_lock(directory, args.principal):
        current = kdc.inspect(args.principal)
        if current is not None:
            raise KdcError(f"principal already exists at KVNO {current}; no mutation; use export-only if authorized")
        require_absent(keytab_path(directory, args.principal, 1))
        kdc.preflight_export()
        # Recheck immediately before the one mutation attempt.
        if kdc.inspect(args.principal) is not None:
            raise KdcError("principal appeared during preflight; no mutation")
        try:
            kdc.mutate("create", args.principal)
            kvno = kdc.inspect(args.principal)
            if kvno is None:
                raise KdcError("new principal not observable")
            path = export_verified(kdc, args.principal, kvno, directory)
        except (KdcError, OSError) as exc:
            raise KdcError(f"creation was attempted; {exc}. Inspect first; recover with rekey_principal.py --export-only, never blindly retry") from exc
        report("create", args.principal, None, kvno, path)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    common_args(p)
    p.add_argument("--approve-create", required=True, action="store_true",
                   help="explicitly authorize one KDC principal creation and keytab export")
    args = p.parse_args(argv)
    try:
        create(args)
    except (KdcError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("ERROR: interrupted; KDC outcome may be unknown; inspect before recovery", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
