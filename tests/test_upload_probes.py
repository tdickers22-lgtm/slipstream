"""Tests for receiver-aware upload probes."""

from __future__ import annotations

import asyncio

import httpx

from slipstream.probes.upload import (
    probe_direct_upload_target,
    probe_upload_helper,
    probe_upload_target,
)
from slipstream.receiver import app as receiver_app


def test_direct_upload_probe_against_receiver() -> None:
    async def go():
        transport = httpx.ASGITransport(app=receiver_app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://receiver",
            timeout=30.0,
        ) as client:
            return await probe_direct_upload_target(
                client,
                "http://receiver/out.bin",
                {},
                4096,
            )

    probe = asyncio.run(go())
    assert probe.ok
    assert probe.probe_mbps > 0
    assert probe.first_byte_ms is not None


def test_direct_upload_probe_reports_unavailable_target() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, request=request)

    async def go():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="http://target") as client:
            return await probe_direct_upload_target(
                client,
                "http://target/out.bin",
                {},
                4096,
            )

    probe = asyncio.run(go())
    assert not probe.ok
    assert "unavailable" in (probe.error or "")


def test_generic_accept_ranges_does_not_claim_upload_support() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, headers={"Accept-Ranges": "bytes"}, request=request)

    async def go() -> bool:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await probe_upload_target(client, "http://target/out.bin", {})

    assert not asyncio.run(go())


def test_only_explicit_put_range_advertisement_is_accepted() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(204, headers={"Accept-Put-Ranges": "bytes"}, request=request)

    async def go() -> bool:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await probe_upload_target(client, "http://target/out.bin", {})

    assert asyncio.run(go())


def test_upload_helper_probe_uses_helper_to_target_bottleneck() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/helper/health":
            return httpx.Response(
                200,
                request=request,
                json={"status": "ok", "upload": {"content_range_relay": True}},
            )
        if request.url.path == "/helper/upload-probe":
            return httpx.Response(
                200,
                request=request,
                json={"bytes": 4096, "throughput_mbps": 200.0},
            )
        if request.url.path == "/helper/upload-target-probe":
            return httpx.Response(
                200,
                request=request,
                json={"bytes": 4096, "throughput_mbps": 50.0},
            )
        return httpx.Response(404, request=request)

    async def go():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="http://mesh") as client:
            return await probe_upload_helper(
                client,
                "http://mesh/helper",
                "",
                4096,
                "http://receiver/out.bin",
            )

    probe = asyncio.run(go())
    assert probe.ok
    assert probe.probe_mbps == 50.0
    assert probe.origin_probe_mbps == 50.0
    assert probe.probe_bytes == 4096
