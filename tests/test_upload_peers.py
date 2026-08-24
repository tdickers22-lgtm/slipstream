"""Upload helper discovery can use configured LAN peers."""

from __future__ import annotations

import asyncio

import httpx

from slipstream.engine.upload import _gather_upload_helpers
from slipstream.peers import PeerCredential, PeerRegistry


def test_gather_upload_helpers_uses_configured_peer_when_coordinator_absent() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/coord/helpers":
            return httpx.Response(503, request=request)
        if request.url.path == "/peer/health":
            return httpx.Response(
                200,
                request=request,
                json={"status": "ok", "upload": {"content_range_relay": True}},
            )
        if request.url.path == "/peer/upload-probe":
            return httpx.Response(
                200,
                request=request,
                json={"bytes": 4096, "throughput_mbps": 100.0},
            )
        if request.url.path == "/peer/upload-target-probe":
            return httpx.Response(
                200,
                request=request,
                json={"bytes": 4096, "throughput_mbps": 80.0},
            )
        return httpx.Response(404, request=request)

    async def go():
        registry = PeerRegistry()
        registry.add(PeerCredential(url="http://mesh/peer"))
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="http://mesh") as client:
            return await _gather_upload_helpers(
                client,
                "http://mesh/coord",
                "http://receiver/out.bin",
                "",
                "auto",
                0,
                4096,
                peer_registry=registry,
            )

    probes = asyncio.run(go())
    assert probes is not None
    assert len(probes) == 1
    assert probes[0].url == "http://mesh/peer"
    assert probes[0].probe_mbps == 80.0


def test_gather_upload_helpers_strict_https_policy_skips_http_peer(
    monkeypatch,
) -> None:
    monkeypatch.setenv("SLIPSTREAM_REQUIRE_HTTPS_HELPERS", "1")

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/coord/helpers"
        return httpx.Response(200, request=request, json={"helpers": []})

    async def go():
        registry = PeerRegistry()
        registry.add(PeerCredential(url="http://mesh/peer"))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await _gather_upload_helpers(
                client,
                "http://mesh/coord",
                "http://receiver/out.bin",
                "",
                "auto",
                0,
                4096,
                peer_registry=registry,
            )

    assert asyncio.run(go()) == []
