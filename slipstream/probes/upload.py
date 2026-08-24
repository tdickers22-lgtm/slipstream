"""Probe upload targets and upload-relay helpers."""

from __future__ import annotations

import asyncio
import sys
import time

import httpx

from ..constants import FETCH_TIMEOUT, MAX_UPLOAD_PROBE_BYTES
from ..models import DirectProbe, HelperProbe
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
    if not r.is_success:
        return False

    # ``Accept-Ranges`` describes ranged GETs, not ranged PUTs.  Treating it
    # as an upload capability can turn an ordinary PUT endpoint into a set of
    # destructive partial overwrites.  Only explicit upload advertisements
    # are accepted here.
    slipstream_protocols = {
        item.strip().lower()
        for item in r.headers.get("slipstream-upload", "").split(",")
        if item.strip()
    }
    if "content-range-v1" in slipstream_protocols:
        return True

    put_ranges = {
        item.strip().lower()
        for item in r.headers.get("accept-put-ranges", "").split(",")
        if item.strip()
    }
    return "bytes" in put_ranges


def _receiver_probe_url(target_url: str) -> str:
    """Return the Slipstream receiver probe endpoint for an upload target."""
    parsed = httpx.URL(target_url)
    base = parsed.copy_with(path="/_slipstream/upload-probe", query=None, fragment=None)
    return str(base)


async def probe_direct_upload_target(
    client: httpx.AsyncClient,
    target_url: str,
    headers: dict[str, str],
    probe_bytes: int,
) -> DirectProbe:
    """Measure client-to-receiver upload throughput when the target supports it.

    The probe endpoint is intentionally separate from the upload path so this
    does not create or mutate the destination object. Generic upload targets
    will normally return 404/405; callers should treat that as an unavailable
    direct measurement and fall back to priors or conservative defaults.
    """
    expected = min(MAX_UPLOAD_PROBE_BYTES, max(1, probe_bytes))
    body = b"\0" * expected
    probe_url = _receiver_probe_url(target_url)
    probe_headers = {**headers, "Content-Type": "application/octet-stream"}
    t0 = time.perf_counter()
    try:
        r = await client.post(
            probe_url,
            params={"bytes": expected},
            headers=probe_headers,
            content=body,
            timeout=FETCH_TIMEOUT,
        )
        first_byte_ms = (time.perf_counter() - t0) * 1000
        r.raise_for_status()
        data = r.json()
        received = int(data.get("bytes") or 0)
        if received != expected:
            return DirectProbe(
                ok=False,
                first_byte_ms=first_byte_ms,
                error=f"direct upload probe short read: got {received} of {expected}",
            )
        probe_mbps = float(data.get("throughput_mbps") or 0.0)
    except (httpx.HTTPError, ValueError) as e:
        return DirectProbe(ok=False, error=f"direct upload probe unavailable: {e}")

    elapsed = time.perf_counter() - t0
    if probe_mbps <= 0:
        probe_mbps = expected * 8 / elapsed / 1e6 if elapsed > 0 else 0.0
    return DirectProbe(
        ok=True,
        probe_mbps=probe_mbps,
        first_byte_ms=first_byte_ms,
        score=helper_score(probe_mbps, first_byte_ms, expected),
    )


async def probe_upload_helper(
    client: httpx.AsyncClient,
    helper: str,
    secret: str,
    probe_bytes: int,
    target_url: str | None = None,
) -> HelperProbe:
    """Measure upload relay throughput.

    The primary probe measures client->helper. When ``target_url`` is a
    Slipstream-aware receiver, a second helper->target probe refines the
    estimate and ``probe_mbps`` becomes the bottleneck of the two legs.
    """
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
    target_mbps, target_rtt_ms = await _probe_helper_to_target(
        client, helper, secret, target_url, expected
    )
    effective_mbps = min(probe_mbps, target_mbps) if target_mbps > 0 else probe_mbps
    score_rtt = max(
        rtt for rtt in (health_rtt_ms, target_rtt_ms) if rtt is not None
    ) if target_rtt_ms is not None else health_rtt_ms
    return HelperProbe(
        url=helper,
        ok=True,
        health_rtt_ms=health_rtt_ms,
        fetch_rtt_ms=target_rtt_ms,
        origin_probe_mbps=target_mbps,
        probe_mbps=effective_mbps,
        probe_bytes=expected,
        score=helper_score(effective_mbps, score_rtt, expected),
        region=region,
        auth_secret=secret or None,
    )


async def _probe_helper_to_target(
    client: httpx.AsyncClient,
    helper: str,
    secret: str,
    target_url: str | None,
    expected: int,
) -> tuple[float, float | None]:
    """Ask helper to measure helper->receiver upload throughput."""
    if not target_url:
        return 0.0, None
    auth = {"Authorization": f"Bearer {secret}"} if secret else {}
    t0 = time.perf_counter()
    try:
        r = await client.post(
            f"{helper.rstrip('/')}/upload-target-probe",
            params={"url": target_url, "bytes": expected},
            headers=auth,
            timeout=FETCH_TIMEOUT,
        )
        rtt_ms = (time.perf_counter() - t0) * 1000
        if r.status_code in (404, 405):
            return 0.0, None
        r.raise_for_status()
        data = r.json()
        received = int(data.get("bytes") or 0)
        if received != expected:
            return 0.0, rtt_ms
        return float(data.get("throughput_mbps") or 0.0), rtt_ms
    except (httpx.HTTPError, ValueError):
        return 0.0, None


async def select_upload_helpers(
    client: httpx.AsyncClient,
    helpers: list[str],
    secret: str,
    max_helpers: int,
    probe_bytes: int,
    target_url: str | None = None,
) -> list[HelperProbe]:
    """Probe ``helpers`` for upload relay and return the scored subset."""
    plural = "s" if len(helpers) != 1 else ""
    print(f"probing {len(helpers)} helper{plural} for upload relay")
    probes = await asyncio.gather(
        *[probe_upload_helper(client, h, secret, probe_bytes, target_url) for h in helpers]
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
                parts.append(f"{probe.probe_mbps:.1f} Mbps effective upload probe")
            if probe.origin_probe_mbps:
                parts.append(f"{probe.origin_probe_mbps:.1f} Mbps helper-to-target probe")
            if probe.health_rtt_ms is not None:
                parts.append(f"{probe.health_rtt_ms:.0f} ms health RTT")
            print(f"  - {'; '.join(parts)}")
        return ok

    print("upload helper probe failures:", file=sys.stderr)
    for probe in probes:
        print(f"  - {helper_label(probe.url)}: {probe.error or 'unknown error'}", file=sys.stderr)
    return []
