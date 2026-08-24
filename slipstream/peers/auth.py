"""Per-peer authentication tokens.

A peer entry is ``(url, secret?)``. If the peer runs with ``SLIPSTREAM_SECRET``
set, the client must send ``Authorization: Bearer <secret>``. Peers on the
user's own LAN often run with no secret (relying on LAN isolation); remote
peers over WAN should always set one.

Credentials are stored in ``~/.slipstream/peers.json`` as a JSON array of
``{"url": ..., "secret": ..., "name": ...}`` objects so users can edit by
hand without running the daemon.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlparse

from ..utils import atomic_write_json, open_private_text

DEFAULT_PATH = Path(os.environ.get("SLIPSTREAM_PEERS_FILE", "~/.slipstream/peers.json")).expanduser()


@dataclass
class PeerCredential:
    """Stored configuration for a single peer."""

    url: str
    secret: str = ""
    name: str = ""


def normalize_peer_url(value: str) -> str:
    """Return a safe helper base URL without embedded credentials or queries."""
    url = value.strip().rstrip("/")
    if not url or len(url) > 8192:
        raise ValueError("peer URL must be between 1 and 8192 characters")
    if any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in url):
        raise ValueError("peer URL must not contain whitespace or control characters")
    parsed = urlparse(url)
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError("peer URL has an invalid port") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "peer URL must be absolute http(s) without credentials, query, or fragment"
        )
    return url


def load_credentials(path: Path | None = None) -> list[PeerCredential]:
    """Read the peers config file, if any. Returns ``[]`` on any read error."""
    target = Path(path) if path else DEFAULT_PATH
    if not target.exists():
        return []
    try:
        with open_private_text(target, "r") as credential_file:
            raw = json.load(credential_file)
    except (json.JSONDecodeError, OSError):
        return []
    if not isinstance(raw, list):
        return []

    creds: list[PeerCredential] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not isinstance(url, str):
            continue
        try:
            url = normalize_peer_url(url)
        except ValueError:
            continue
        creds.append(
            PeerCredential(
                url=url,
                secret=str(item.get("secret", "") or ""),
                name=str(item.get("name", "") or ""),
            )
        )
    return creds


def save_credentials(creds: list[PeerCredential], path: Path | None = None) -> None:
    """Persist ``creds`` to disk (atomic write)."""
    target = Path(path) if path else DEFAULT_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    normalized = [
        asdict(
            PeerCredential(
                url=normalize_peer_url(credential.url),
                secret=credential.secret,
                name=credential.name,
            )
        )
        for credential in creds
    ]
    atomic_write_json(target, normalized)
