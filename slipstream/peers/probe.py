"""Two-leg probe for LAN peers: source -> peer, peer -> target.

Leg A uses the helper's existing ``/probe`` endpoint, which measures how
fast the peer can fetch bytes from the *source*. Leg B uses a new
``/self-probe`` endpoint that serves N zero bytes from the peer's RAM so
the client can measure peer->client LAN bandwidth in isolation.

The effective peer throughput is ``min(leg_a, leg_b)`` because bytes flow
serially through the peer. RTT is dominated by the WAN leg.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

import httpx

from ..constants import FETCH_TIMEOUT, STREAM_CHUNK_SIZE
from ..models import HelperProbe
from ..scoring import helper_score
from ..utils import helper_label
from .auth import PeerCredential


@dataclass
class TwoLegProbe:
    """Result of a two-leg peer probe."""

    url: str
    ok: bool
    leg_a_mbps: float = 0.0  # source -> peer
    leg_b_mbps: float = 0.0  # peer -> client (LAN)
    leg_a_rtt_ms: float | None = None
    leg_b_rtt_ms: float | None = None
    name: str | None = None
    probe_bytes: int = 0
    error: str | None = None
    auth_secret: str | None = None

    @property
    def effective_mbps(self) -> float:
        """Bottleneck-leg throughput. Zero unless both legs measured."""
        if self.leg_a_mbps <= 0 or self.leg_b_mbps <= 0:
            return 0.0
        return min(self.leg_a_mbps, self.leg_b_mbps)

    def to_helper_probe(self) -> HelperProbe:
        """Shape a TwoLegProbe as a HelperProbe for compatibility with the engine."""
        rtt_ms = self.leg_a_rtt_ms
        return HelperProbe(
            url=self.url,
            ok=self.ok,
            health_rtt_ms=self.leg_b_rtt_ms,
            fetch_rtt_ms=rtt_ms,
            origin_rtt_ms=rtt_ms,
            origin_probe_mbps=self.leg_a_mbps,
            probe_mbps=self.effective_mbps,
            probe_bytes=self.probe_bytes,
            score=helper_score(self.effective_mbps, rtt_ms, 100 * 1024 * 1024),
            region=self.name or "lan-peer",
            error=self.error,
            auth_secret=self.auth_secret,
        )


async def probe_peer(
    client: httpx.AsyncClient,
    cred: PeerCredential,
    source_url: str,
    source_size: int,
    probe_bytes: int,
) -> TwoLegProbe:
    """Probe both legs of a LAN peer for the given source."""
    auth = {"Authorization": f"Bearer {cred.secret}"} if cred.secret else {}
    expected = max(1, min(source_size, probe_bytes))

    health = await _health_or_error(client, cred, auth)
    if health is not None:
        return TwoLegProbe(url=cred.url, ok=False, error=health, name=cred.name)

    leg_a_mbps, leg_a_rtt_ms = await _leg_a(client, cred, auth, source_url, expected)
    leg_b_mbps, leg_b_rtt_ms = await probe_peer_leg_b(client, cred, expected)

    err: str | None = None
    if leg_a_mbps <= 0:
        err = "leg A (source -> peer) failed"
    elif leg_b_mbps <= 0:
        err = "leg B (peer -> client) failed"

    return TwoLegProbe(
        url=cred.url,
        ok=err is None,
        leg_a_mbps=leg_a_mbps,
        leg_b_mbps=leg_b_mbps,
        leg_a_rtt_ms=leg_a_rtt_ms,
        leg_b_rtt_ms=leg_b_rtt_ms,
        name=cred.name or helper_label(cred.url),
        probe_bytes=expected,
        error=err,
        auth_secret=cred.secret or None,
    )


async def probe_peer_leg_b(
    client: httpx.AsyncClient, cred: PeerCredential, expected: int
) -> tuple[float, float | None]:
    """Measure peer -> client LAN throughput using ``/self-probe``."""
    auth = {"Authorization": f"Bearer {cred.secret}"} if cred.secret else {}
    url = f"{cred.url.rstrip('/')}/self-probe"
    received = 0
    first_byte_ms: float | None = None
    t0 = time.perf_counter()
    try:
        async with client.stream(
            "GET",
            url,
            params={"bytes": expected},
            headers=auth,
            timeout=FETCH_TIMEOUT,
        ) as r:
            r.raise_for_status()
            async for chunk in r.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE):
                if first_byte_ms is None:
                    first_byte_ms = (time.perf_counter() - t0) * 1000
                received += len(chunk)
    except httpx.HTTPError:
        return 0.0, None
    elapsed = time.perf_counter() - t0
    if received != expected or elapsed <= 0:
        return 0.0, first_byte_ms
    # Phase 2.2: TTFB-adjusted steady-state Mbps (see probes.direct).
    if first_byte_ms is not None:
        transfer_elapsed = max(elapsed - (first_byte_ms / 1000.0), 1e-3)
        return received * 8 / transfer_elapsed / 1e6, first_byte_ms
    return received * 8 / elapsed / 1e6, first_byte_ms


async def _health_or_error(
    client: httpx.AsyncClient, cred: PeerCredential, auth: dict[str, str]
) -> str | None:
    try:
        r = await client.get(
            f"{cred.url.rstrip('/')}/auth-check",
            headers=auth,
            timeout=10.0,
        )
        r.raise_for_status()
    except httpx.HTTPError as e:
        return f"health failed: {e}"
    return None


async def _leg_a(
    client: httpx.AsyncClient,
    cred: PeerCredential,
    auth: dict[str, str],
    source_url: str,
    expected: int,
) -> tuple[float, float | None]:
    """Ask the peer to fetch ``expected`` bytes from ``source_url`` via /probe."""
    try:
        r = await client.get(
            f"{cred.url.rstrip('/')}/probe",
            params={"url": source_url, "bytes": expected},
            headers=auth,
            timeout=FETCH_TIMEOUT,
        )
        if r.status_code in (404, 405):
            return 0.0, None
        r.raise_for_status()
        data = r.json()
        received = int(data.get("bytes") or 0)
        if received != expected:
            return 0.0, None
        mbps = float(data.get("throughput_mbps") or 0.0)
        rtt = float(data.get("first_byte_ms")) if data.get("first_byte_ms") is not None else None
        return mbps, rtt
    except (httpx.HTTPError, ValueError):
        return 0.0, None
