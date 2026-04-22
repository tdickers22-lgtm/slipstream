"""Cache-aware helper probing and planner lane modeling."""

from __future__ import annotations

import asyncio

import httpx

from slipstream.models import HelperProbe
from slipstream.planner.core import helper_lane_from_probe
from slipstream.planner.models import LaneKind
from slipstream.probes.helpers import probe_helper


def test_probe_helper_marks_cache_hit() -> None:
    payload = b"x" * 4096

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/helper/health":
            return httpx.Response(200, request=request, json={"status": "ok", "region": "iad"})
        if request.url.path == "/helper/cache":
            return httpx.Response(
                200,
                request=request,
                json={
                    "hit": True,
                    "bytes": len(payload),
                    "sha256": "abc",
                    "content_identity": "cid",
                },
            )
        if request.url.path == "/helper/probe":
            return httpx.Response(
                200,
                request=request,
                json={
                    "bytes": len(payload),
                    "throughput_mbps": 500.0,
                    "first_byte_ms": 3.0,
                    "region": "iad",
                },
            )
        if request.url.path == "/helper/fetch":
            return httpx.Response(200, request=request, content=payload)
        return httpx.Response(404, request=request)

    async def go() -> HelperProbe:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="http://mesh") as client:
            return await probe_helper(
                client,
                "http://mesh/helper",
                "https://origin.example/file",
                len(payload),
                "",
                len(payload),
            )

    probe = asyncio.run(go())
    assert probe.ok
    assert probe.probe_bytes == len(payload)
    assert probe.cache_hit
    assert probe.cache_bytes == len(payload)
    assert probe.cache_sha256 == "abc"
    assert probe.cache_content_identity == "cid"


def test_cache_probe_becomes_cache_lane() -> None:
    lane = helper_lane_from_probe(
        HelperProbe(
            url="https://helper.example",
            ok=True,
            probe_mbps=900.0,
            fetch_rtt_ms=4.0,
            cache_hit=True,
        )
    )

    assert lane.kind == LaneKind.CACHE
    assert lane.trust_level == "helper-cache"
    assert "cache-hit" in lane.tags
