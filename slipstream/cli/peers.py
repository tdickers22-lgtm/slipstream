"""CLI helpers for LAN peer discovery and pairing."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from urllib.parse import urlparse

import httpx

from ..peers import (
    PeerCredential,
    advertisement_to_json,
    discover_peers,
    load_credentials,
    save_credentials,
)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="slipstream peers",
        description="Discover, approve, and manage trusted LAN peer helpers.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="list configured peer helpers")

    discover = sub.add_parser("discover", help="discover advertising LAN peer helpers")
    discover.add_argument("--timeout", type=float, default=1.0, help="discovery timeout seconds")
    discover.add_argument("--json", action="store_true", help="print machine-readable JSON")

    add = sub.add_parser("add", help="add a peer URL without probing it")
    add.add_argument("url")
    add.add_argument("--secret", default="")
    add.add_argument("--name", default="")

    pair = sub.add_parser("pair", help="health-check a peer URL, then save it")
    pair.add_argument("url")
    pair.add_argument("--secret", default="")
    pair.add_argument("--name", default="")

    remove = sub.add_parser("remove", help="remove a configured peer URL")
    remove.add_argument("url")
    return p


def peer_cli_main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "list":
            _print_configured_peers()
            return
        if args.command == "discover":
            peers = asyncio.run(discover_peers(timeout_s=max(0.1, args.timeout)))
            if args.json:
                print(json.dumps([advertisement_to_json(p) for p in peers], indent=2))
            else:
                _print_discovered_peers(peers)
            return
        if args.command == "add":
            _save_peer(PeerCredential(args.url, args.secret, args.name))
            print(f"added peer: {args.url}")
            return
        if args.command == "pair":
            cred = asyncio.run(_pair_peer(args.url, args.secret, args.name))
            _save_peer(cred)
            print(f"paired peer: {cred.name or cred.url} ({cred.url})")
            return
        if args.command == "remove":
            removed = _remove_peer(args.url)
            if not removed:
                print(f"error: peer not configured: {args.url}", file=sys.stderr)
                sys.exit(2)
            print(f"removed peer: {args.url}")
            return
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(2)
    except httpx.HTTPError as e:
        print(f"error: peer health check failed: {e}", file=sys.stderr)
        sys.exit(2)


def _print_configured_peers() -> None:
    peers = load_credentials()
    if not peers:
        print("no configured peers")
        return
    for peer in peers:
        name = f" ({peer.name})" if peer.name else ""
        auth = "auth" if peer.secret else "no auth"
        print(f"{peer.url}{name} - {auth}")


def _print_discovered_peers(peers) -> None:  # noqa: ANN001
    if not peers:
        print("no peers discovered")
        return
    for peer in peers:
        name = f" ({peer.name})" if peer.name else ""
        auth = "auth required" if peer.requires_auth else "no auth advertised"
        print(f"{peer.url}{name} - {auth}")


async def _pair_peer(url: str, secret: str = "", name: str = "") -> PeerCredential:
    _validate_peer_url(url)
    headers = {"Authorization": f"Bearer {secret}"} if secret else {}
    async with httpx.AsyncClient(timeout=5.0) as client:
        r = await client.get(f"{url.rstrip('/')}/health", headers=headers)
        r.raise_for_status()
        health = r.json()
    peer_name = name or str(health.get("hostname") or health.get("region") or "")
    return PeerCredential(url=url.rstrip("/"), secret=secret, name=peer_name)


def _save_peer(cred: PeerCredential) -> None:
    _validate_peer_url(cred.url)
    existing = {p.url: p for p in load_credentials()}
    existing[cred.url.rstrip("/")] = PeerCredential(
        url=cred.url.rstrip("/"),
        secret=cred.secret,
        name=cred.name,
    )
    save_credentials(list(existing.values()))


def _remove_peer(url: str) -> bool:
    target = url.rstrip("/")
    peers = load_credentials()
    kept = [p for p in peers if p.url.rstrip("/") != target]
    if len(kept) == len(peers):
        return False
    save_credentials(kept)
    return True


def _validate_peer_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("peer URL must be absolute http(s)")
