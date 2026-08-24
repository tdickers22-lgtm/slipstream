"""Integrity checks for generic single-PUT uploads."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx

from slipstream.constants import STREAM_CHUNK_SIZE
from slipstream.engine.upload import (
    open_upload_session,
    upload_chunk_once,
    upload_file,
    upload_single_put,
)
from slipstream.errors import UploadError
from slipstream.models import Lane, RangeChunk
from slipstream.telemetry import NullEmitter, set_emitter


def test_single_put_succeeds_only_for_the_exact_stable_file(tmp_path: Path) -> None:
    source = tmp_path / "stable.bin"
    source.write_bytes(b"stable payload")
    seen = bytearray()

    async def handler(request: httpx.Request) -> httpx.Response:
        async for chunk in request.stream:
            seen.extend(chunk)
        return httpx.Response(201, request=request)

    async def go() -> int:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await upload_single_put(
                client,
                source,
                "https://receiver.example/file.bin",
                {},
                "application/octet-stream",
            )

    set_emitter(NullEmitter())
    assert asyncio.run(go()) == 0
    assert bytes(seen) == source.read_bytes()


def test_single_put_reports_file_mutation_even_after_remote_success(
    tmp_path: Path,
) -> None:
    source = tmp_path / "mutable.bin"
    original = b"a" * (STREAM_CHUNK_SIZE * 2)
    source.write_bytes(original)
    seen = bytearray()

    async def handler(request: httpx.Request) -> httpx.Response:
        first = True
        async for chunk in request.stream:
            seen.extend(chunk)
            if first:
                first = False
                source.write_bytes(b"b" * len(original))
        return httpx.Response(200, request=request)

    async def go() -> int:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await upload_single_put(
                client,
                source,
                "https://receiver.example/file.bin",
                {},
                "application/octet-stream",
            )

    set_emitter(NullEmitter())
    assert asyncio.run(go()) == 1
    assert seen != source.read_bytes()


def test_upload_session_rejects_non_object_json() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request, json=[])

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await open_upload_session(
                client,
                "https://receiver.example/file.bin",
                {},
                size=4,
                file_sha256="a" * 64,
            )

    try:
        asyncio.run(go())
    except UploadError as exc:
        assert "invalid upload-session response" in str(exc)
    else:
        raise AssertionError("non-object session JSON was accepted")


def test_chunk_upload_rejects_non_object_receipt(tmp_path: Path) -> None:
    source = tmp_path / "payload.bin"
    source.write_bytes(b"data")

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        return httpx.Response(200, request=request, json=[])

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await upload_chunk_once(
                client,
                Lane(kind="direct", label="direct"),
                source,
                "https://receiver.example/file.bin",
                4,
                RangeChunk(index=0, start=0, end=3),
                {},
                [],
                "application/octet-stream",
                "",
                type("Progress", (), {"update": lambda self, amount: None})(),
                "session-id",
                "a" * 64,
            )

    try:
        asyncio.run(go())
    except UploadError as exc:
        assert "invalid upload receipt" in str(exc)
    else:
        raise AssertionError("non-object upload receipt was accepted")


def test_chunk_upload_reports_short_local_range_as_upload_error(
    tmp_path: Path,
) -> None:
    source = tmp_path / "short.bin"
    source.write_bytes(b"no")

    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("an invalid local range must not reach the network")

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await upload_chunk_once(
                client,
                Lane(kind="direct", label="direct"),
                source,
                "https://receiver.example/file.bin",
                4,
                RangeChunk(index=0, start=0, end=3),
                {},
                [],
                "application/octet-stream",
                "",
                type("Progress", (), {"update": lambda self, amount: None})(),
                "session-id",
                "a" * 64,
            )

    try:
        asyncio.run(go())
    except UploadError as exc:
        assert "could not read upload range" in str(exc)
    else:
        raise AssertionError("short local range did not raise UploadError")


def test_chunked_upload_rejects_file_size_change_during_setup(tmp_path: Path) -> None:
    source = tmp_path / "mutable.bin"
    source.write_bytes(b"data")

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "OPTIONS":
            source.write_bytes(b"larger")
            return httpx.Response(
                204,
                request=request,
                headers={"Slipstream-Upload": "content-range-v1"},
            )
        raise AssertionError(f"unexpected request after mutation: {request.method}")

    async def go() -> int:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await upload_file(
                source,
                "https://receiver.example/file.bin",
                "https://coordinator.example",
                "",
                False,
                "direct",
                True,
                0,
                4,
                4,
                1,
                "content-range",
                [],
                "application/octet-stream",
                http_client=client,
            )

    assert asyncio.run(go()) == 2


def test_upload_rejects_injectable_content_type_before_network(tmp_path: Path) -> None:
    source = tmp_path / "payload.bin"
    source.write_bytes(b"data")

    async def go() -> int:
        return await upload_file(
            source,
            "https://receiver.example/file.bin",
            "https://coordinator.example",
            "",
            False,
            "direct",
            True,
            0,
            4,
            4,
            1,
            "single-put",
            [],
            "application/octet-stream\r\nX-Injected: yes",
        )

    assert asyncio.run(go()) == 2
