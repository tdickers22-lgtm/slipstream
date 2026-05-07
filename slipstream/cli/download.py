"""Argparse entrypoint for the ``slipstream`` download CLI."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

from ..constants import (
    DEFAULT_CHUNK_ATTEMPTS,
    DEFAULT_COORDINATOR,
    DEFAULT_PROBE_BYTES,
    planner_enabled_from_env,
)
from ..engine.download import download
from ..manifests.download import part_path_for
from ..peers import PeerRegistry
from ..product import DEFAULT_PRODUCT_MODEL, PRODUCT_MODELS, resolve_download_options
from ..telemetry import JSONLEmitter, set_emitter
from ..utils import parse_size, safe_filename
from .jobs import jobs_cli_main
from .peers import peer_cli_main
from .receipts import receipts_cli_main
from .shell import shell_cli_main
from .upload import upload_cli_main


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="slipstream",
        description="Download a file through adaptive direct/helper ranged fetch lanes.",
    )
    p.add_argument("url", help="source URL to download")
    p.add_argument("-o", "--output", help="output path (default: filename from URL)")
    p.add_argument(
        "-c", "--coordinator",
        default=os.environ.get("SLIPSTREAM_COORDINATOR", DEFAULT_COORDINATOR),
        help="coordinator base URL (env: SLIPSTREAM_COORDINATOR)",
    )
    p.add_argument(
        "-s", "--secret",
        default=os.environ.get("SLIPSTREAM_SECRET", ""),
        help="shared secret for helper auth (env: SLIPSTREAM_SECRET)",
    )
    p.add_argument("-f", "--force", action="store_true", help="overwrite output if it already exists")
    p.add_argument(
        "--mode", choices=("auto", "direct", "hybrid", "helpers"), default="auto",
        help="lane selection mode (default: auto)",
    )
    p.add_argument(
        "--product-model",
        choices=tuple(PRODUCT_MODELS),
        default=DEFAULT_PRODUCT_MODEL,
        help=(
            "download preset for auto mode: "
            + ", ".join(PRODUCT_MODELS)
            + f" (default: {DEFAULT_PRODUCT_MODEL})"
        ),
    )
    p.add_argument("--no-resume", action="store_true", help="ignore any existing .part manifest and restart the partial download")
    p.add_argument(
        "--max-helpers", type=int, default=0,
        help="maximum helpers to select after probing (default: all usable helpers)",
    )
    p.add_argument(
        "--chunk-size", type=parse_size, default=None,
        help="fixed range chunk size, e.g. 32m or 64m (default: auto)",
    )
    p.add_argument(
        "--probe-bytes", type=parse_size, default=DEFAULT_PROBE_BYTES,
        help="bytes to fetch through each helper when scoring it (default: 256k)",
    )
    p.add_argument("--no-helper-probe", action="store_true", help="skip destination probing and use coordinator order")
    p.add_argument("--probe-helpers", action="store_true", help="force destination probing even when all helpers will be used")
    p.add_argument(
        "--chunk-attempts", type=int, default=DEFAULT_CHUNK_ATTEMPTS,
        help=f"max attempts for a chunk across helpers before failing (default: {DEFAULT_CHUNK_ATTEMPTS})",
    )
    p.add_argument(
        "--planner",
        action="store_true",
        help="force planner on (overrides SLIPSTREAM_PLANNER=0)",
    )
    p.add_argument(
        "--no-planner",
        action="store_true",
        help="use the legacy v1 lane picker (env: SLIPSTREAM_PLANNER=0)",
    )
    p.add_argument(
        "--telemetry-file",
        default=os.environ.get("SLIPSTREAM_TELEMETRY_FILE", ""),
        help="append JSONL planner/engine events to this file (env: SLIPSTREAM_TELEMETRY_FILE)",
    )
    p.add_argument(
        "--receipt",
        action="store_true",
        default=os.environ.get("SLIPSTREAM_RECEIPTS", "").lower() in {"1", "true", "yes"},
        help="write a final transfer receipt next to the artifact (env: SLIPSTREAM_RECEIPTS)",
    )
    p.add_argument(
        "--peer", action="append", default=[],
        help="LAN peer URL to use as a helper (repeatable); also env SLIPSTREAM_PEERS",
    )
    return p


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "upload":
        upload_cli_main(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] in {"peer", "peers"}:
        peer_cli_main(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] in {"job", "jobs"}:
        jobs_cli_main(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] in {"receipt", "receipts"}:
        receipts_cli_main(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "shell":
        shell_cli_main(sys.argv[2:])
        return

    args = build_parser().parse_args()
    _validate(args)

    if args.telemetry_file:
        set_emitter(JSONLEmitter(args.telemetry_file))

    registry = PeerRegistry.from_defaults()
    for peer_url in args.peer or []:
        registry.add_url(peer_url.strip())

    output = Path(args.output) if args.output else Path(safe_filename(args.url))
    use_planner = False
    if args.no_planner:
        use_planner = False
    elif args.planner:
        use_planner = True
    else:
        use_planner = planner_enabled_from_env()
    options = resolve_download_options(
        product_model=args.product_model,
        requested_mode=args.mode,
        requested_planner=use_planner,
        requested_max_helpers=args.max_helpers,
        requested_probe_helpers=args.probe_helpers,
    )
    try:
        rc = asyncio.run(
            download(
                args.url, output, args.coordinator, args.secret, args.force, options.mode,
                not args.no_resume, options.max_helpers, args.chunk_size, args.probe_bytes,
                args.no_helper_probe, options.force_probe, args.chunk_attempts,
                use_planner=options.planner,
                peer_registry=registry if registry else None,
                write_receipt=args.receipt,
            )
        )
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        print(f"partial state kept for resume: {part_path_for(output)}", file=sys.stderr)
        sys.exit(130)
    sys.exit(rc)


def _validate(args: argparse.Namespace) -> None:
    if args.max_helpers < 0:
        print("error: --max-helpers must be >= 0", file=sys.stderr)
        sys.exit(2)
    if args.chunk_attempts < 1:
        print("error: --chunk-attempts must be >= 1", file=sys.stderr)
        sys.exit(2)
    parsed = urlparse(args.url)
    if parsed.scheme not in ("http", "https"):
        print(f"error: unsupported URL scheme {parsed.scheme!r}", file=sys.stderr)
        sys.exit(2)
    if not parsed.hostname:
        print("error: URL has no host", file=sys.stderr)
        sys.exit(2)
