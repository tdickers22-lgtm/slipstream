"""Source metadata resolution behavior."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from slipstream.errors import DownloadError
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


def test_resolve_source_rejects_redirect_to_metadata_address() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "example.com":
            return httpx.Response(
                302,
                request=request,
                headers={"location": "http://169.254.169.254/latest/meta-data"},
            )
        return httpx.Response(200, request=request)

    async def go() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url="https://example.com",
            follow_redirects=True,
        ) as client:
            await resolve_source(client, "https://example.com/file.bin")

    with pytest.raises(DownloadError, match="internal"):
        asyncio.run(go())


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


def test_resolve_source_rejects_wrong_probe_content_range() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, request=request, headers={"content-length": "100"})
        return httpx.Response(
            206,
            request=request,
            headers={"content-range": "bytes 9-9/100"},
            content=b"x",
        )

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await resolve_source(client, "https://example.com/file.bin")

    with pytest.raises(DownloadError, match="Content-Range mismatch"):
        asyncio.run(go())


def test_resolve_source_rejects_validator_change_during_probe() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(
                200,
                request=request,
                headers={"content-length": "100", "etag": '"v1"'},
            )
        return httpx.Response(
            206,
            request=request,
            headers={"content-range": "bytes 0-0/100", "etag": '"v2"'},
            content=b"x",
        )

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await resolve_source(client, "https://example.com/file.bin")

    with pytest.raises(DownloadError, match="ETag changed while resolving"):
        asyncio.run(go())


def test_resolve_source_carries_range_probe_validators_after_head_failure() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            raise httpx.RemoteProtocolError("HEAD unsupported")
        return httpx.Response(
            206,
            request=request,
            headers={
                "content-range": "bytes 0-0/100",
                "etag": '"v1"',
                "last-modified": "Wed, 22 Apr 2026 00:00:00 GMT",
            },
            content=b"x",
        )

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await resolve_source(client, "https://example.com/file.bin")

    source = asyncio.run(go())

    assert source.etag == '"v1"'
    assert source.last_modified == "Wed, 22 Apr 2026 00:00:00 GMT"


def test_resolve_source_accepts_explicit_empty_object() -> None:
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        return httpx.Response(
            200,
            request=request,
            headers={"content-length": "0", "accept-ranges": "bytes", "etag": '"empty"'},
        )

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await resolve_source(client, "https://example.com/empty.bin")

    source = asyncio.run(go())
    assert source.size == 0
    assert source.supports_ranges is False
    assert source.etag == '"empty"'
    assert calls == ["HEAD"]
