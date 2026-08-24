"""Fail-closed integrity checks for ranged download responses."""

from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path

import httpx
import pytest

from slipstream.engine.download import (
    SourceChangedError,
    _fetch_head_bytes,
    download,
    download_direct_whole,
    fetch_range_once,
)
from slipstream.errors import DownloadError
from slipstream.models import Lane, SourceInfo
from slipstream.peers import PeerRegistry


class _Progress:
    def __init__(self) -> None:
        self.total = 0

    def update(self, amount: int) -> None:
        self.total += amount


class _CountingStream(httpx.AsyncByteStream):
    def __init__(self, content: bytes) -> None:
        self.content = content
        self.iterations = 0

    async def __aiter__(self):
        self.iterations += 1
        yield self.content


def _run_fetch(
    tmp_path: Path,
    handler,
    *,
    lane: Lane | None = None,
    start: int = 0,
    end: int = 3,
    source_size: int = 100,
    etag: str | None = '"v1"',
    last_modified: str | None = None,
) -> tuple[str, bytes, _Progress]:
    target = tmp_path / "part.bin"
    target.write_bytes(b"\0" * source_size)
    progress = _Progress()

    async def go() -> str:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            fd = os.open(target, os.O_RDWR)
            try:
                digest, _ = await fetch_range_once(
                    client,
                    lane or Lane(kind="direct", label="direct"),
                    "https://origin.example/file.bin",
                    start,
                    end,
                    fd,
                    "",
                    progress,
                    source_size=source_size,
                    source_etag=etag,
                    source_last_modified=last_modified,
                )
                return digest
            finally:
                os.close(fd)

    digest = asyncio.run(go())
    return digest, target.read_bytes(), progress


def test_wrong_content_range_is_rejected_before_sparse_file_write(
    tmp_path: Path,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["range"] == "bytes=0-3"
        assert request.headers["if-range"] == '"v1"'
        return httpx.Response(
            206,
            request=request,
            headers={"content-range": "bytes 9-12/100", "etag": '"v1"'},
            content=b"EVIL",
        )

    with pytest.raises(DownloadError, match="Content-Range mismatch"):
        _run_fetch(tmp_path, handler)

    assert (tmp_path / "part.bin").read_bytes()[:4] == b"\0" * 4


def test_ranged_response_requires_exact_total_size(tmp_path: Path) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            206,
            request=request,
            headers={"content-range": "bytes 0-3/101", "etag": '"v1"'},
            content=b"data",
        )

    with pytest.raises(SourceChangedError, match="source size changed"):
        _run_fetch(tmp_path, handler)


def test_changed_etag_is_rejected_before_write(tmp_path: Path) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            206,
            request=request,
            headers={"content-range": "bytes 0-3/100", "etag": '"v2"'},
            content=b"data",
        )

    with pytest.raises(SourceChangedError, match="ETag changed"):
        _run_fetch(tmp_path, handler)

    assert (tmp_path / "part.bin").read_bytes()[:4] == b"\0" * 4


def test_valid_direct_range_writes_only_requested_offset(tmp_path: Path) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            206,
            request=request,
            headers={"content-range": "bytes 10-13/100", "etag": '"v1"'},
            content=b"data",
        )

    digest, body, progress = _run_fetch(tmp_path, handler, start=10, end=13)

    assert digest == hashlib.sha256(b"data").hexdigest()
    assert body[10:14] == b"data"
    assert body[:10] == b"\0" * 10
    assert progress.total == 4


def test_helper_must_prove_origin_range(tmp_path: Path) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["size"] == "100"
        assert request.url.params["etag"] == '"v1"'
        return httpx.Response(200, request=request, content=b"data")

    helper = Lane(
        kind="helper", label="helper:test", helper_url="https://helper.example"
    )
    with pytest.raises(DownloadError, match="source range proof"):
        _run_fetch(tmp_path, handler, lane=helper)


def test_helper_source_proof_is_validated_and_accepted(tmp_path: Path) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            headers={
                "x-slipstream-source-content-range": "bytes 0-3/100",
                "x-slipstream-source-etag": '"v1"',
            },
            content=b"data",
        )

    helper = Lane(
        kind="helper", label="helper:test", helper_url="https://helper.example"
    )
    digest, body, _ = _run_fetch(tmp_path, handler, lane=helper)

    assert digest == hashlib.sha256(b"data").hexdigest()
    assert body[:4] == b"data"


def test_helper_source_change_signal_is_fatal(tmp_path: Path) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            request=request,
            headers={"x-slipstream-source-changed": "1"},
        )

    helper = Lane(
        kind="helper", label="helper:test", helper_url="https://helper.example"
    )
    with pytest.raises(SourceChangedError, match="representation changed"):
        _run_fetch(tmp_path, handler, lane=helper)


def test_fatal_download_failure_returns_cleanly_and_keeps_resume_state(
    tmp_path: Path,
) -> None:
    payload_size = 4

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(
                200,
                request=request,
                headers={
                    "Content-Length": str(payload_size),
                    "Accept-Ranges": "bytes",
                    "ETag": '"v1"',
                },
            )
        return httpx.Response(503, request=request)

    output = tmp_path / "failed.bin"

    async def go() -> int:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            follow_redirects=True,
        ) as client:
            return await download(
                "https://origin.example/file.bin",
                output,
                "https://coordinator.example",
                "",
                False,
                "direct",
                True,
                0,
                payload_size,
                payload_size,
                False,
                False,
                1,
                peer_registry=PeerRegistry(),
                http_client=client,
            )

    assert asyncio.run(go()) == 1
    assert not output.exists()
    assert output.with_suffix(".bin.part").exists()


def test_compression_sample_does_not_consume_server_that_ignores_range() -> None:
    body = _CountingStream(b"large body that must not be buffered")

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request, stream=body)

    async def go() -> bytes:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await _fetch_head_bytes(client, "https://origin.example/file", 4)

    assert asyncio.run(go()) == b""
    assert body.iterations == 0


def test_compression_sample_failure_falls_back_without_aborting() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, request=request)

    async def go() -> bytes:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await _fetch_head_bytes(client, "https://origin.example/file", 4)

    assert asyncio.run(go()) == b""


def test_direct_whole_download_rejects_long_response_before_writing_past_size(
    tmp_path: Path,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request, content=b"too long")

    output = tmp_path / "bounded.bin"
    source = SourceInfo(
        final_url="https://origin.example/file",
        size=4,
        supports_ranges=False,
    )

    async def go() -> int:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await download_direct_whole(
                client,
                source,
                output,
                False,
                allow_compression_probe=False,
            )

    assert asyncio.run(go()) == 1
    assert not output.exists()
    assert not output.with_suffix(".bin.part").exists()
