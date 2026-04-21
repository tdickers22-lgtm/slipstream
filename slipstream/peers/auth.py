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

DEFAULT_PATH = Path(os.environ.get("SLIPSTREAM_PEERS_FILE", "~/.slipstream/peers.json")).expanduser()


@dataclass
class PeerCredential:
    """Stored configuration for a single peer."""

    url: str
    secret: str = ""
    name: str = ""

    def secret_for_requests(self) -> str:
        return self.secret or ""


def load_credentials(path: Path | None = None) -> list[PeerCredential]:
    """Read the peers config file, if any. Returns ``[]`` on any read error."""
    target = Path(path) if path else DEFAULT_PATH
    if not target.exists():
        return []
    try:
        raw = json.loads(target.read_text())
    except (json.JSONDecodeError, OSError):
        return []
    if not isinstance(raw, list):
        return []

    creds: list[PeerCredential] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not isinstance(url, str) or not url:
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
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps([asdict(c) for c in creds], indent=2, sort_keys=True))
    tmp.replace(target)
