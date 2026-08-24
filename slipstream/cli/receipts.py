"""CLI helpers for final transfer receipts."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ..manifests.receipts import verify_receipt


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="slipstream receipts",
        description="Inspect and verify Slipstream transfer receipts.",
    )
    sub = p.add_subparsers(dest="command", required=True)
    verify = sub.add_parser("verify", help="verify a receipt against its artifact")
    verify.add_argument("receipt", help="path to *.slipstream-receipt.json or *.receipt.json")
    verify.add_argument("--json", action="store_true", help="print machine-readable JSON")
    return p


def receipts_cli_main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if args.command != "verify":
        return
    try:
        result = verify_receipt(Path(args.receipt))
    except (OSError, ValueError) as exc:
        print(f"error: could not read receipt: {exc}", file=sys.stderr)
        sys.exit(2)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"receipt: {result['receipt']}")
        print(f"artifact: {result['artifact']}")
        print(f"sha256: {'ok' if result['sha256_ok'] else 'mismatch'}")
        print(f"signature: {result['signature_status']}")
    if not result["sha256_ok"] or result["signature_status"] == "invalid":
        sys.exit(1)
