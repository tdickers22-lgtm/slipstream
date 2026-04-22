"""Source metadata resolution behavior."""

from __future__ import annotations

import asyncio

import httpx

from slipstream.probes.source import resolve_source


def test_resolve_source_falls_back_to_range_get_when_head_fails() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        assert request.headers.get("range") == "bytes=0-0"
        return httpx.Response(
            206,
            request=request,
            headers={
                "content-range": "bytes 0-0/104857600",
                "accept-ranges": "bytes",
            },
            content=b"x",
        )

    async def go():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url="https://example.com",
            follow_redirects=True,
        ) as client:
            return await resolve_source(client, "https://example.com/100MB.bin")

    source = asyncio.run(go())

    assert source.final_url == "https://example.com/100MB.bin"
    assert source.size == 104857600
    assert source.supports_ranges is True


def test_resolve_source_uses_range_probe_when_head_omits_accept_ranges() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(
                200,
                request=request,
                headers={"content-length": "104857600"},
            )
        assert request.headers.get("range") == "bytes=0-0"
        return httpx.Response(
            206,
            request=request,
            headers={"content-range": "bytes 0-0/104857600"},
            content=b"x",
        )

    async def go():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url="https://example.com",
            follow_redirects=True,
        ) as client:
            return await resolve_source(client, "https://example.com/file.bin")

    source = asyncio.run(go())

    assert source.size == 104857600
    assert source.supports_ranges is True
