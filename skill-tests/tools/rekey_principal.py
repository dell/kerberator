#!/usr/bin/env python3
"""Inspect, rekey, or recover/export a KDC-only test principal's keytab.

Keep create_principal.py in the same directory (shared KDC helpers).
No Kubernetes Principal or Secret is modified. Never automatically retries.
"""
from __future__ import annotations

import argparse
import sys

from create_principal import (Kdc, KdcError, common_args, export_verified,
                              guard_shared, keytab_path, positive_int,
                              principal_lock, private_output, report, require_absent)


def rekey(args: argparse.Namespace) -> None:
    if args.inspect:
        current = Kdc(args).inspect(args.principal)
        report("inspect", args.principal, current, current)
        return
    guard_shared(args)
    kdc = Kdc(args)
    directory = private_output(args.output_dir, args.timeout)
    with principal_lock(directory, args.principal):
        before = kdc.inspect(args.principal)
        if before is None:
            raise KdcError("principal does not exist; use create_principal.py")
        if before != args.expected_kvno:
            raise KdcError(f"expected KVNO {args.expected_kvno}, observed {before}; no mutation")
        # Predict only for collision prevention, never for the exported filename.
        require_absent(keytab_path(directory, args.principal, before if args.export_only else before + 1))
        kdc.preflight_export()
        if kdc.inspect(args.principal) != before:
            raise KdcError("KVNO changed during preflight; no mutation")
        if args.export_only:
            path = export_verified(kdc, args.principal, before, directory)
            report("export-only", args.principal, before, before, path)
            return
        try:
            kdc.mutate("rekey", args.principal)
            after = kdc.inspect(args.principal)
            if after != before + 1:
                raise KdcError(f"unexpected post-rekey KVNO: expected {before + 1}, observed {after}")
            path = export_verified(kdc, args.principal, after, directory)
        except (KdcError, OSError) as exc:
            raise KdcError(f"rekey was attempted; {exc}. Old keys may be stale. Inspect and use --export-only with observed KVNO; do not rekey again") from exc
        report("rekey", args.principal, before, after, path)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    common_args(p)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--inspect", action="store_true", help="read KDC metadata only")
    mode.add_argument("--approve-rekey", action="store_true", help="authorize one rekey and export")
    mode.add_argument("--export-only", action="store_true", help="authorize keytab export without rekeying")
    p.add_argument("--expected-kvno", type=positive_int)
    args = p.parse_args(argv)
    if not args.inspect and args.expected_kvno is None:
        p.error("--expected-kvno is required for rekey and export-only")
    if args.inspect and args.expected_kvno is not None:
        p.error("--expected-kvno is not used with --inspect")
    try:
        rekey(args)
    except (KdcError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("ERROR: interrupted; KDC outcome may be unknown; inspect before recovery", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
