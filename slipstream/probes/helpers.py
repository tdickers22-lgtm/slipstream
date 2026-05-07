"""Probe remote helpers for download-lane capability and select the best ones."""

from __future__ import annotations

import asyncio
import sys
import time

import httpx

from ..constants import FETCH_TIMEOUT, STREAM_CHUNK_SIZE
from ..models import HelperProbe
from ..scoring import helper_score
from ..utils import helper_label


async def probe_helper(
    client: httpx.AsyncClient,
    helper: str,
    source_url: str,
    size: int,
    secret: str,
    probe_bytes: int,
    source_etag: str | None = None,
    source_last_modified: str | None = None,
) -> HelperProbe:
    """Measure a helper's relay capability against ``source_url``.

    Order: /health for liveness + RTT, then optional /probe for origin-side
    throughput, then a /fetch of ``probe_bytes`` for end-to-end relay speed.
    """
    auth = {"Authorization": f"Bearer {secret}"} if secret else {}
    health_rtt_ms, region, err = await _health_check(client, helper)
    if err is not None:
        return err

    if probe_bytes <= 0:
        return HelperProbe(
            url=helper,
            ok=True,
            health_rtt_ms=health_rtt_ms,
            score=helper_score(1.0, health_rtt_ms, size),
            region=region,
        )

    expected = min(size, probe_bytes)
    cache_hit, cache_sha256, cache_content_identity = await _cache_probe(
        client,
        helper,
        source_url,
        expected,
        auth,
        source_etag=source_etag,
        source_last_modified=source_last_modified,
    )
    origin_probe_mbps, origin_rtt_ms, region = await _origin_probe(
        client, helper, source_url, expected, auth, region
    )

    received = 0
    fetch_rtt_ms: float | None = None
    t0 = time.perf_counter()
    try:
        async with client.stream(
            "GET",
            f"{helper.rstrip('/')}/fetch",
            params={"url": source_url, "start": 0, "end": expected - 1},
            headers=auth,
            timeout=FETCH_TIMEOUT,
        ) as r:
            r.raise_for_status()
            fetch_rtt_ms = (time.perf_counter() - t0) * 1000
            async for chunk in r.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE):
                received += len(chunk)
        if received != expected:
            return HelperProbe(
                url=helper,
                ok=False,
                health_rtt_ms=health_rtt_ms,
                fetch_rtt_ms=fetch_rtt_ms,
                error=f"probe short read: got {received} of {expected}",
                region=region,
            )
    except httpx.HTTPError as e:
        return HelperProbe(
            url=helper,
            ok=False,
            health_rtt_ms=health_rtt_ms,
            fetch_rtt_ms=fetch_rtt_ms,
            error=f"fetch probe failed: {e}",
            region=region,
        )

    elapsed = time.perf_counter() - t0
    # Phase 2.2: TTFB-adjusted throughput. Relay fetch TTFB dominates on
    # long-haul helpers (Sydney->us) so raw bytes/elapsed is a bad estimate.
    if fetch_rtt_ms is not None and elapsed > 0:
        transfer_elapsed = max(elapsed - (fetch_rtt_ms / 1000.0), 1e-3)
        probe_mbps = received * 8 / transfer_elapsed / 1e6
    else:
        probe_mbps = received * 8 / elapsed / 1e6 if elapsed > 0 else 0.0
    scored_rtt_ms = (
        (health_rtt_ms or 0.0) + origin_rtt_ms
        if origin_rtt_ms is not None
        else fetch_rtt_ms or health_rtt_ms
    )
    return HelperProbe(
        url=helper,
        ok=True,
        health_rtt_ms=health_rtt_ms,
        fetch_rtt_ms=fetch_rtt_ms,
        origin_rtt_ms=origin_rtt_ms,
        origin_probe_mbps=origin_probe_mbps,
        probe_mbps=probe_mbps,
        probe_bytes=expected,
        score=helper_score(probe_mbps, scored_rtt_ms, size),
        region=region,
        cache_hit=cache_hit,
        cache_bytes=expected if cache_hit else 0,
        cache_sha256=cache_sha256,
        cache_content_identity=cache_content_identity,
    )


async def _health_check(
    client: httpx.AsyncClient, helper: str
) -> tuple[float | None, str | None, HelperProbe | None]:
    t0 = time.perf_counter()
    try:
        r = await client.get(f"{helper.rstrip('/')}/health", timeout=10.0)
        r.raise_for_status()
    except httpx.HTTPError as e:
        return None, None, HelperProbe(url=helper, ok=False, error=f"health failed: {e}")
    rtt_ms = (time.perf_counter() - t0) * 1000
    try:
        region = r.json().get("region") or None
    except ValueError:
        region = None
    return rtt_ms, region, None


async def _origin_probe(
    client: httpx.AsyncClient,
    helper: str,
    source_url: str,
    expected: int,
    auth: dict[str, str],
    region: str | None,
) -> tuple[float, float | None, str | None]:
    """Hit /probe if the helper exposes it (older helpers do not)."""
    try:
        r = await client.get(
            f"{helper.rstrip('/')}/probe",
            params={"url": source_url, "bytes": expected},
            headers=auth,
            timeout=FETCH_TIMEOUT,
        )
        if r.status_code in (404, 405):
            return 0.0, None, region
        r.raise_for_status()
        data = r.json()
        received = int(data.get("bytes") or 0)
        if received != expected:
            return 0.0, None, region
        return (
            float(data.get("throughput_mbps") or 0.0),
            float(data.get("first_byte_ms") or 0.0),
            data.get("region") or region,
        )
    except (httpx.HTTPError, ValueError):
        return 0.0, None, region


async def _cache_probe(
    client: httpx.AsyncClient,
    helper: str,
    source_url: str,
    expected: int,
    auth: dict[str, str],
    source_etag: str | None = None,
    source_last_modified: str | None = None,
) -> tuple[bool, str | None, str | None]:
    """Ask whether the helper already has the first probe range cached."""
    if expected <= 0:
        return False, None, None
    params: dict[str, int | str] = {"url": source_url, "start": 0, "end": expected - 1}
    if source_etag:
        params["etag"] = source_etag
    if source_last_modified:
        params["last_modified"] = source_last_modified
    try:
        r = await client.get(
            f"{helper.rstrip('/')}/cache",
            params=params,
            headers=auth,
            timeout=10.0,
        )
        if r.status_code in (404, 405):
            return False, None, None
        r.raise_for_status()
        data = r.json()
    except (httpx.HTTPError, ValueError):
        return False, None, None
    if not bool(data.get("hit")):
        return False, None, None
    return (
        True,
        str(data.get("sha256") or "") or None,
        str(data.get("content_identity") or "") or None,
    )


async def select_helpers(
    client: httpx.AsyncClient,
    helpers: list[str],
    source_url: str,
    size: int,
    secret: str,
    max_helpers: int,
    probe_bytes: int,
    skip_probe: bool,
    force_probe: bool,
    source_etag: str | None = None,
    source_last_modified: str | None = None,
) -> list[HelperProbe]:
    """Decide which helpers to use for this destination, optionally probing."""
    selected_count = max_helpers if max_helpers > 0 else len(helpers)
    selected_count = min(selected_count, len(helpers))
    probe_needed = force_probe or selected_count < len(helpers)

    if skip_probe or not probe_needed:
        selected = helpers[: max_helpers or None]
        if not skip_probe and not probe_needed:
            plural = "s" if len(selected) != 1 else ""
            print(f"using all {len(selected)} helper{plural}; skipping destination probe")
        return [HelperProbe(url=helper, ok=True, score=0.0) for helper in selected]

    plural = "s" if len(helpers) != 1 else ""
    print(f"probing {len(helpers)} helper{plural} against destination")
    probes = await asyncio.gather(
        *[
            probe_helper(
                client,
                h,
                source_url,
                size,
                secret,
                probe_bytes,
                source_etag=source_etag,
                source_last_modified=source_last_modified,
            )
            for h in helpers
        ]
    )
    ok = [p for p in probes if p.ok]
    ok.sort(key=lambda p: p.score, reverse=True)

    if max_helpers > 0:
        ok = ok[:max_helpers]

    if ok:
        _print_selected(ok)
        return ok

    print("helper probe failures:", file=sys.stderr)
    for probe in probes:
        print(f"  - {helper_label(probe.url)}: {probe.error or 'unknown error'}", file=sys.stderr)
    return []


def _print_selected(probes: list[HelperProbe]) -> None:
    print("selected helpers:")
    for probe in probes:
        parts = [helper_label(probe.url)]
        if probe.region:
            parts.append(f"region {probe.region}")
        if probe.probe_mbps:
            parts.append(f"{probe.probe_mbps:.1f} Mbps relay probe")
        if probe.origin_probe_mbps:
            parts.append(f"{probe.origin_probe_mbps:.1f} Mbps origin probe")
        if probe.fetch_rtt_ms is not None:
            parts.append(f"{probe.fetch_rtt_ms:.0f} ms relay TTFB")
        if probe.origin_rtt_ms is not None:
            parts.append(f"{probe.origin_rtt_ms:.0f} ms origin TTFB")
        elif probe.health_rtt_ms is not None:
            parts.append(f"{probe.health_rtt_ms:.0f} ms health RTT")
        if probe.cache_hit:
            parts.append("cache hit for probe range")
        print(f"  - {'; '.join(parts)}")
