"""Argparse entrypoint for the ``slipstream upload`` CLI."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from .. import __version__
from ..constants import (
    DEFAULT_CHUNK_ATTEMPTS,
    DEFAULT_COORDINATOR,
    DEFAULT_PROBE_BYTES,
    planner_enabled_from_env,
)
from ..engine.upload import upload_file
from ..manifests.upload import upload_manifest_path_for
from ..peers import PeerRegistry, normalize_peer_url
from ..telemetry import JSONLEmitter, set_emitter
from ..utils import parse_size


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="slipstream upload",
        description=(
            "Upload a file through adaptive direct/helper chunk lanes when the receiver "
            "supports Content-Range PUT."
        ),
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("file", help="local file to upload")
    p.add_argument("url", help="absolute HTTP(S) upload target")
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
    p.add_argument("-f", "--force", action="store_true", help="ignore any existing upload manifest")
    p.add_argument(
        "--mode", choices=("auto", "direct", "hybrid", "helpers"), default="auto",
        help="lane selection mode (default: auto)",
    )
    p.add_argument(
        "--upload-protocol", choices=("auto", "content-range", "single-put"), default="auto",
        help="upload protocol (default: auto)",
    )
    p.add_argument(
        "--upload-header", action="append", default=[],
        help="header to forward to the upload target, e.g. 'Authorization: Bearer ...'",
    )
    p.add_argument(
        "--content-type", default="application/octet-stream",
        help="Content-Type for the upload body",
    )
    p.add_argument(
        "--no-resume", action="store_true",
        help="ignore any existing upload manifest and restart local upload state",
    )
    p.add_argument(
        "--max-helpers", type=int, default=0,
        help="maximum helpers to select after probing (default: all usable helpers)",
    )
    p.add_argument(
        "--chunk-size", type=parse_size, default=None,
        help="fixed chunk size, e.g. 32m or 64m (default: auto)",
    )
    p.add_argument(
        "--probe-bytes", type=parse_size, default=DEFAULT_PROBE_BYTES,
        help="bytes to upload to each helper when scoring it (default: 256k)",
    )
    p.add_argument(
        "--chunk-attempts", type=int, default=DEFAULT_CHUNK_ATTEMPTS,
        help=f"max attempts for an upload chunk before failing (default: {DEFAULT_CHUNK_ATTEMPTS})",
    )
    planner = p.add_mutually_exclusive_group()
    planner.add_argument(
        "--planner",
        action="store_true",
        help="force planner on (overrides SLIPSTREAM_PLANNER=0)",
    )
    planner.add_argument(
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
        "--peer", action="append", default=[],
        help="LAN peer URL to use as an upload relay (repeatable); also env SLIPSTREAM_PEERS",
    )
    p.add_argument(
        "--receipt",
        action="store_true",
        default=os.environ.get("SLIPSTREAM_RECEIPTS", "").lower() in {"1", "true", "yes"},
        help="write a final transfer receipt next to the upload manifest (env: SLIPSTREAM_RECEIPTS)",
    )
    return p


def upload_cli_main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.max_helpers < 0:
        print("error: --max-helpers must be >= 0", file=sys.stderr)
        sys.exit(2)
    if args.chunk_attempts < 1:
        print("error: --chunk-attempts must be >= 1", file=sys.stderr)
        sys.exit(2)

    if args.telemetry_file:
        set_emitter(JSONLEmitter(args.telemetry_file))

    registry = PeerRegistry.from_defaults()
    for peer_url in args.peer or []:
        try:
            registry.add_url(normalize_peer_url(peer_url))
        except ValueError as exc:
            parser.error(str(exc))

    if args.no_planner:
        use_planner = False
    elif args.planner:
        use_planner = True
    else:
        use_planner = planner_enabled_from_env()

    try:
        rc = asyncio.run(
            upload_file(
                Path(args.file), args.url, args.coordinator, args.secret, args.force,
                args.mode, not args.no_resume, args.max_helpers, args.chunk_size,
                args.probe_bytes, args.chunk_attempts, args.upload_protocol,
                args.upload_header, args.content_type,
                use_planner=use_planner,
                write_receipt=args.receipt,
                peer_registry=registry if registry else None,
            )
        )
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        print(
            f"upload manifest kept for resume: {upload_manifest_path_for(Path(args.file), args.url)}",
            file=sys.stderr,
        )
        sys.exit(130)
    sys.exit(rc)
