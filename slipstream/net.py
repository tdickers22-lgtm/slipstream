"""Network helpers: multi-WAN bind addresses and HTTP client factories."""

from __future__ import annotations

import os

import httpx

from .policy.wan_graph import load_wan_policy, order_bind_addresses

_DEFAULT_CONNECT = httpx.Timeout(connect=15.0, read=120.0, write=60.0, pool=15.0)


def parse_bind_addresses() -> list[str]:
    """Comma-separated egress IPs for multi-WAN parallel direct lanes.

    When non-empty, the download engine probes and schedules one direct lane
    per address (``httpx.AsyncHTTPTransport(local_address=...)``). Unbound
    traffic is not used so each path is independent.

    Env: ``SLIPSTREAM_BIND_ADDRESSES`` — e.g. ``192.168.1.10,10.0.0.5``.
    """
    raw = os.environ.get("SLIPSTREAM_BIND_ADDRESSES", "").strip()
    if not raw:
        return []
    addrs = [x.strip() for x in raw.split(",") if x.strip()]
    policy = load_wan_policy()
    return order_bind_addresses(addrs, policy)


def make_async_client(
    *,
    local_address: str | None = None,
    limits: httpx.Limits | None = None,
    timeout: httpx.Timeout | float | None = None,
) -> httpx.AsyncClient:
    """Build an :class:`httpx.AsyncClient` for transfers, optionally socket-bound."""
    lim = limits or httpx.Limits(max_connections=200, max_keepalive_connections=100)
    to = timeout if timeout is not None else _DEFAULT_CONNECT
    if local_address:
        transport = httpx.AsyncHTTPTransport(local_address=local_address)
        return httpx.AsyncClient(
            transport=transport,
            limits=lim,
            follow_redirects=True,
            timeout=to,
        )
    return httpx.AsyncClient(limits=lim, follow_redirects=True, timeout=to)
