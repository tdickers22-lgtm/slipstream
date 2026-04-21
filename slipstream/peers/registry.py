"""Unified peer discovery from env + config file (+ future mDNS)."""

from __future__ import annotations

import os
from pathlib import Path

from .auth import PeerCredential, load_credentials


def load_peers_from_env(env_var: str = "SLIPSTREAM_PEERS") -> list[PeerCredential]:
    """Parse a comma-separated list of peer URLs from an env var."""
    raw = os.environ.get(env_var, "")
    creds: list[PeerCredential] = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        creds.append(PeerCredential(url=entry))
    return creds


class PeerRegistry:
    """Merge peers discovered from multiple sources, de-duped by URL."""

    def __init__(self) -> None:
        self._by_url: dict[str, PeerCredential] = {}

    @classmethod
    def from_defaults(
        cls, config_path: Path | None = None, env_var: str = "SLIPSTREAM_PEERS"
    ) -> "PeerRegistry":
        r = cls()
        for cred in load_credentials(config_path):
            r.add(cred)
        for cred in load_peers_from_env(env_var):
            r.add(cred)
        return r

    def add(self, cred: PeerCredential) -> None:
        existing = self._by_url.get(cred.url)
        if existing is None:
            self._by_url[cred.url] = cred
            return
        if cred.secret and not existing.secret:
            existing.secret = cred.secret
        if cred.name and not existing.name:
            existing.name = cred.name

    def add_url(self, url: str, secret: str = "", name: str = "") -> None:
        self.add(PeerCredential(url=url, secret=secret, name=name))

    def peers(self) -> list[PeerCredential]:
        return list(self._by_url.values())

    def __len__(self) -> int:
        return len(self._by_url)

    def __bool__(self) -> bool:
        return bool(self._by_url)
