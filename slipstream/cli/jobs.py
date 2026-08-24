"""CLI helpers for daemon-managed transfer jobs."""

from __future__ import annotations

import argparse
import json
import os
import sys

from ..agent.daemon_client import DaemonClient, DaemonUnreachable


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="slipstream jobs",
        description="Inspect and control jobs managed by slipstream-daemon.",
    )
    p.add_argument(
        "--daemon",
        default=os.environ.get("SLIPSTREAM_DAEMON", "http://127.0.0.1:8765"),
        help="daemon base URL (env: SLIPSTREAM_DAEMON)",
    )
    sub = p.add_subparsers(dest="command", required=True)
    list_cmd = sub.add_parser("list", help="list daemon jobs")
    list_cmd.add_argument("--json", action="store_true")
    for name in ("pause", "resume", "cancel"):
        cmd = sub.add_parser(name, help=f"{name} a daemon job")
        cmd.add_argument("job_id")
    return p


def jobs_cli_main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        client = DaemonClient(args.daemon)
        if args.command == "list":
            jobs = client.list_downloads()
            if args.json:
                print(json.dumps(jobs, indent=2, sort_keys=True))
            else:
                _print_jobs(jobs)
            return
        if args.command == "pause":
            job = client.pause_download(args.job_id)
        elif args.command == "resume":
            job = client.resume_download(args.job_id)
        elif args.command == "cancel":
            job = client.cancel_download(args.job_id)
        else:
            return
    except DaemonUnreachable as e:
        print(f"error: daemon not reachable: {e}", file=sys.stderr)
        sys.exit(2)
    except ValueError as e:
        print(f"error: invalid daemon URL: {e}", file=sys.stderr)
        sys.exit(2)
    print(f"{job['id']}: {job['status']}")


def _print_jobs(jobs: list[dict]) -> None:
    if not jobs:
        print("no jobs")
        return
    for job in jobs:
        print(f"{job.get('id')}: {job.get('status')} {job.get('operation')} {job.get('output')}")
