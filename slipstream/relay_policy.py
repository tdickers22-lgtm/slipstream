"""Policy for remote helper relays (TLS and visibility)."""

from __future__ import annotations

import os
from ipaddress import ip_address
from urllib.parse import urlparse


def require_https_helpers() -> bool:
    """When true, reject every plaintext helper, including private addresses."""
    return os.environ.get("SLIPSTREAM_REQUIRE_HTTPS_HELPERS", "").lower() in {
        "1",
        "true",
        "yes",
    }


def allow_insecure_public_helpers() -> bool:
    """Explicit compatibility escape hatch for public ``http://`` helpers."""
    return os.environ.get("SLIPSTREAM_ALLOW_INSECURE_PUBLIC_HELPERS", "").lower() in {
        "1",
        "true",
        "yes",
    }


def _private_literal_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        address = ip_address(host)
    except ValueError:
        return False
    return address.is_private or address.is_loopback or address.is_link_local


def filter_helper_urls_for_policy(
    urls: list[str], *, coordinator_url: str | None = None
) -> list[str]:
    """Allow HTTPS globally and tightly scope coordinator-provided HTTP relays.

    A public coordinator must not be able to turn the client into an SSRF
    primitive by returning a loopback, RFC1918, or metadata-service address.
    Plaintext is therefore accepted by default only when it stays on the same
    host as an explicitly plaintext coordinator (the local-stack use case).
    """
    out: list[str] = []
    for u in urls:
        if not isinstance(u, str) or not u or len(u) > 8192:
            continue
        if u != u.strip() or any(
            char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in u
        ):
            continue
        parsed = urlparse(u)
        try:
            parsed.port
        except ValueError:
            continue
        if (
            parsed.scheme == "https"
            and parsed.hostname
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
            and (
                not _private_literal_host(parsed.hostname)
                or _same_host_as_coordinator(parsed.hostname, coordinator_url)
            )
        ):
            out.append(u)
            continue
        if (
            parsed.scheme == "http"
            and parsed.hostname
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
            and not require_https_helpers()
            and (
                _same_host_as_coordinator(
                    parsed.hostname, coordinator_url, require_http=True
                )
                or allow_insecure_public_helpers()
            )
        ):
            out.append(u)
    return out


def _same_host_as_coordinator(
    host: str,
    coordinator_url: str | None,
    *,
    require_http: bool = False,
) -> bool:
    if not coordinator_url:
        return False
    coordinator = urlparse(coordinator_url)
    coordinator_host = coordinator.hostname
    if not coordinator_host or (require_http and coordinator.scheme != "http"):
        return False
    if host.lower() == coordinator_host.lower():
        return True
    if not _private_literal_host(host) or not _private_literal_host(coordinator_host):
        return False
    try:
        helper_ip = ip_address("127.0.0.1" if host.lower() == "localhost" else host)
        coordinator_ip = ip_address(
            "127.0.0.1" if coordinator_host.lower() == "localhost" else coordinator_host
        )
    except ValueError:
        return False
    return helper_ip == coordinator_ip or (helper_ip.is_loopback and coordinator_ip.is_loopback)
