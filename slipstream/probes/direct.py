"""Measure direct-path Range GET throughput and first-byte latency."""

from __future__ import annotations

import time

import httpx

from ..constants import FETCH_TIMEOUT, STREAM_CHUNK_SIZE
from ..models import DirectProbe
from ..scoring import helper_score


async def probe_direct(
    client: httpx.AsyncClient, source_url: str, size: int, probe_bytes: int
) -> DirectProbe:
    """Fetch a small leading Range through the direct path and score it."""
    expected = min(size, max(1, probe_bytes))
    headers = {"Range": f"bytes=0-{expected - 1}", "Accept-Encoding": "identity"}
    received = 0
    first_byte_ms: float | None = None
    t0 = time.perf_counter()

    try:
        async with client.stream(
            "GET",
            source_url,
            headers=headers,
            timeout=FETCH_TIMEOUT,
            follow_redirects=False,
        ) as r:
            if r.status_code != 206:
                return DirectProbe(ok=False, error=f"range probe returned HTTP {r.status_code}")
            async for chunk in r.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE):
                if first_byte_ms is None:
                    first_byte_ms = (time.perf_counter() - t0) * 1000
                received += len(chunk)
                if received > expected:
                    return DirectProbe(
                        ok=False,
                        first_byte_ms=first_byte_ms,
                        error=f"range probe read more than {expected} bytes",
                    )
    except httpx.HTTPError as e:
        return DirectProbe(ok=False, first_byte_ms=first_byte_ms, error=str(e))

    elapsed = time.perf_counter() - t0
    if received != expected:
        return DirectProbe(
            ok=False,
            first_byte_ms=first_byte_ms,
            error=f"range probe short read: got {received} of {expected}",
        )

    probe_mbps = _steady_mbps(received, elapsed, first_byte_ms)
    return DirectProbe(
        ok=True,
        probe_mbps=probe_mbps,
        first_byte_ms=first_byte_ms,
        score=helper_score(probe_mbps, first_byte_ms, size),
    )


def _steady_mbps(received: int, elapsed: float, first_byte_ms: float | None) -> float:
    """Report the *transfer* portion of the probe, not TCP/TLS setup.

    Phase 2.2: on high-RTT links a 256 KB probe can be 90% startup and 10%
    transfer, which makes the raw ``bytes / elapsed`` number wildly
    pessimistic vs real steady-state throughput. Subtracting TTFB gives a
    much closer estimate.
    """
    if elapsed <= 0:
        return 0.0
    if first_byte_ms is None:
        return received * 8 / elapsed / 1e6
    transfer_elapsed = max(elapsed - (first_byte_ms / 1000.0), 1e-3)
    return received * 8 / transfer_elapsed / 1e6
