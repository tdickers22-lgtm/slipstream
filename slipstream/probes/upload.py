"""Probe upload targets and upload-relay helpers."""

from __future__ import annotations

import asyncio
import sys
import time

import httpx

from ..constants import FETCH_TIMEOUT, MAX_UPLOAD_PROBE_BYTES
from ..models import HelperProbe
from ..scoring import helper_score
from ..utils import helper_label


async def probe_upload_target(
    client: httpx.AsyncClient, target_url: str, headers: dict[str, str]
) -> bool:
    """Return True when the receiver advertises chunked Content-Range upload."""
    try:
        r = await client.options(target_url, headers=headers)
    except httpx.HTTPError:
        return False
    support = " ".join(
        [
            r.headers.get("slipstream-upload", ""),
            r.headers.get("accept-put-ranges", ""),
            r.headers.get("accept-ranges", ""),
            r.headers.get("allow", ""),
        ]
    ).lower()
    return "content-range" in support or "bytes" in support


async def probe_upload_helper(
    client: httpx.AsyncClient, helper: str, secret: str, probe_bytes: int
) -> HelperProbe:
    """Measure client-to-helper upload throughput via /upload-probe."""
    auth = {"Authorization": f"Bearer {secret}"} if secret else {}
    health_rtt_ms: float | None = None
    region: str | None = None
    try:
        t0 = time.perf_counter()
        r = await client.get(f"{helper.rstrip('/')}/health", timeout=10.0)
        r.raise_for_status()
        health_rtt_ms = (time.perf_counter() - t0) * 1000
        data = r.json()
        region = data.get("region") or None
        if not data.get("upload", {}).get("content_range_relay"):
            return HelperProbe(url=helper, ok=False, error="helper does not advertise upload relay")
    except (httpx.HTTPError, ValueError) as e:
        return HelperProbe(url=helper, ok=False, error=f"health failed: {e}")

    expected = min(MAX_UPLOAD_PROBE_BYTES, max(1, probe_bytes))
    body = b"\0" * expected
    t0 = time.perf_counter()
    try:
        r = await client.post(
            f"{helper.rstrip('/')}/upload-probe",
            params={"bytes": expected},
            headers=auth,
            content=body,
            timeout=FETCH_TIMEOUT,
        )
        r.raise_for_status()
        data = r.json()
        received = int(data.get("bytes") or 0)
        if received != expected:
            return HelperProbe(
                url=helper,
                ok=False,
                health_rtt_ms=health_rtt_ms,
                error=f"upload probe short read: got {received} of {expected}",
                region=region,
            )
        probe_mbps = float(data.get("throughput_mbps") or 0.0)
        region = data.get("region") or region
    except (httpx.HTTPError, ValueError) as e:
        return HelperProbe(
            url=helper,
            ok=False,
            health_rtt_ms=health_rtt_ms,
            error=f"upload probe failed: {e}",
            region=region,
        )

    elapsed = time.perf_counter() - t0
    if probe_mbps <= 0:
        probe_mbps = expected * 8 / elapsed / 1e6 if elapsed > 0 else 0.0
    return HelperProbe(
        url=helper,
        ok=True,
        health_rtt_ms=health_rtt_ms,
        probe_mbps=probe_mbps,
        score=helper_score(probe_mbps, health_rtt_ms, expected),
        region=region,
    )


async def select_upload_helpers(
    client: httpx.AsyncClient,
    helpers: list[str],
    secret: str,
    max_helpers: int,
    probe_bytes: int,
) -> list[HelperProbe]:
    """Probe ``helpers`` for upload relay and return the scored subset."""
    plural = "s" if len(helpers) != 1 else ""
    print(f"probing {len(helpers)} helper{plural} for upload relay")
    probes = await asyncio.gather(
        *[probe_upload_helper(client, h, secret, probe_bytes) for h in helpers]
    )
    ok = [p for p in probes if p.ok]
    ok.sort(key=lambda p: p.score, reverse=True)
    if max_helpers > 0:
        ok = ok[:max_helpers]

    if ok:
        print("selected upload helpers:")
        for probe in ok:
            parts = [helper_label(probe.url)]
            if probe.region:
                parts.append(f"region {probe.region}")
            if probe.probe_mbps:
                parts.append(f"{probe.probe_mbps:.1f} Mbps client-to-helper probe")
            if probe.health_rtt_ms is not None:
                parts.append(f"{probe.health_rtt_ms:.0f} ms health RTT")
            print(f"  - {'; '.join(parts)}")
        return ok

    print("upload helper probe failures:", file=sys.stderr)
    for probe in probes:
        print(f"  - {helper_label(probe.url)}: {probe.error or 'unknown error'}", file=sys.stderr)
    return []
