"""Policy for remote helper relays (TLS and visibility)."""

from __future__ import annotations

import os
from urllib.parse import urlparse


def require_https_helpers() -> bool:
    """When true, drop ``http://`` coordinator helper URLs so relays use TLS only."""
    return os.environ.get("SLIPSTREAM_REQUIRE_HTTPS_HELPERS", "").lower() in {
        "1",
        "true",
        "yes",
    }


def filter_helper_urls_for_policy(urls: list[str]) -> list[str]:
    """Apply :func:`require_https_helpers` to a helper URL list."""
    if not require_https_helpers():
        return urls
    out: list[str] = []
    for u in urls:
        if urlparse(u).scheme == "https":
            out.append(u)
    return out
