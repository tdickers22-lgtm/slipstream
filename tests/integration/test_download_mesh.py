"""End-to-end download tests against a fake in-process HTTP mesh.

Blueprint §5: deterministic integration coverage without loopback TCP.
"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request
from starlette.responses import Response

from slipstream.chunking import build_chunks
from slipstream.engine.download import download
from slipstream.manifests.download import make_manifest, manifest_path_for, part_path_for
from slipstream.manifests.receipts import download_receipt_path
from slipstream.models import SourceInfo
from slipstream.peers.auth import PeerCredential
from slipstream.peers.registry import PeerRegistry
from slipstream.telemetry import NullEmitter, set_emitter
from slipstream.utils import atomic_write_json, hash_file_range, utc_now

from .fake_mesh import build_mesh_app


def _payload(n: int = 512 * 1024) -> bytes:
    return bytes((i * 17 + 3) % 251 for i in range(n))


@pytest.fixture(autouse=True)
def _telemetry_silent() -> None:
    set_emitter(NullEmitter())
    yield
    set_emitter(NullEmitter())


@pytest.fixture
def priors_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    p = tmp_path / "priors.json"
    monkeypatch.setenv("SLIPSTREAM_PRIORS", str(p))
    monkeypatch.setenv("TQDM_DISABLE", "1")
    return p


def _run(
    tmp_path: Path,
    *,
    mode: str,
    use_planner: bool,
    peer: bool,
) -> int:
    payload = _payload()
    expected_sha = hashlib.sha256(payload).hexdigest()
    out = tmp_path / "out.bin"
    app = build_mesh_app(payload)
    transport = httpx.ASGITransport(app=app)

    reg = PeerRegistry()
    if peer:
        reg.add(PeerCredential(url="http://testserver/peer", name="fake-peer"))

    async def go() -> int:
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            follow_redirects=True,
            timeout=30.0,
        ) as client:
            return await download(
                "http://testserver/file",
                out,
                "http://testserver/coord",
                "",
                True,
                mode,
                True,
                0,
                64 * 1024,
                8192,
                False,
                True,
                5,
                use_planner=use_planner,
                peer_registry=reg,
                http_client=client,
            )

    rc = asyncio.run(go())
    assert rc == 0
    assert hashlib.sha256(out.read_bytes()).hexdigest() == expected_sha


@pytest.mark.parametrize(
    ("mode", "use_planner"),
    [
        ("direct", False),
        ("hybrid", False),
        ("hybrid", True),
        ("helpers", False),
    ],
)
def test_mesh_download_modes(
    tmp_path: Path,
    priors_path: Path,
    mode: str,
    use_planner: bool,
) -> None:
    _run(tmp_path, mode=mode, use_planner=use_planner, peer=False)


def test_mesh_with_lan_peer(
    tmp_path: Path,
    priors_path: Path,
) -> None:
    _run(tmp_path, mode="hybrid", use_planner=True, peer=True)


def test_mesh_download_writes_receipt(
    tmp_path: Path,
    priors_path: Path,
) -> None:
    payload = _payload()
    out = tmp_path / "out.bin"
    app = build_mesh_app(payload)
    transport = httpx.ASGITransport(app=app)

    async def go() -> int:
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            follow_redirects=True,
            timeout=30.0,
        ) as client:
            return await download(
                "http://testserver/file",
                out,
                "http://testserver/coord",
                "",
                True,
                "direct",
                True,
                0,
                64 * 1024,
                8192,
                False,
                True,
                5,
                use_planner=False,
                peer_registry=PeerRegistry(),
                http_client=client,
                write_receipt=True,
            )

    assert asyncio.run(go()) == 0
    receipt = download_receipt_path(out)
    assert receipt.exists()
    assert '"operation": "download"' in receipt.read_text()


def test_mesh_expected_sha256_mismatch_discards_output(
    tmp_path: Path,
    priors_path: Path,
) -> None:
    payload = _payload(64 * 1024)
    out = tmp_path / "untrusted.bin"
    transport = httpx.ASGITransport(app=build_mesh_app(payload))

    async def go() -> int:
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            follow_redirects=True,
        ) as client:
            return await download(
                "http://testserver/file",
                out,
                "http://testserver/coord",
                "",
                True,
                "direct",
                True,
                0,
                16 * 1024,
                8192,
                False,
                True,
                3,
                http_client=client,
                expected_sha256="0" * 64,
            )

    assert asyncio.run(go()) == 1
    assert not out.exists()
    assert not part_path_for(out).exists()
    assert not manifest_path_for(out).exists()


def test_unvalidated_source_falls_back_to_one_direct_response(
    tmp_path: Path,
    priors_path: Path,
    monkeypatch,
) -> None:
    payload = b"one consistent representation"
    app = FastAPI()
    calls = {"full": 0, "coordinator": 0}
    monkeypatch.setenv("SLIPSTREAM_WHOLEFILE_GZIP", "off")

    @app.head("/file")
    async def head_file() -> Response:
        return Response(
            headers={"Content-Length": str(len(payload)), "Accept-Ranges": "bytes"}
        )

    @app.get("/file")
    async def get_file(request: Request) -> Response:
        assert "range" not in request.headers
        calls["full"] += 1
        return Response(content=payload, headers={"Content-Length": str(len(payload))})

    @app.get("/coord/helpers")
    async def helpers() -> dict:
        calls["coordinator"] += 1
        return {"helpers": []}

    out = tmp_path / "consistent.bin"

    async def go() -> int:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            return await download(
                "http://testserver/file",
                out,
                "http://testserver/coord",
                "",
                True,
                "auto",
                True,
                0,
                8,
                8,
                False,
                False,
                3,
                http_client=client,
            )

    assert asyncio.run(go()) == 0
    assert out.read_bytes() == payload
    assert calls == {"full": 1, "coordinator": 0}


def test_download_never_clobbers_file_created_during_transfer(
    tmp_path: Path,
    priors_path: Path,
) -> None:
    payload = b"completed transfer bytes"
    out = tmp_path / "race.bin"
    app = FastAPI()

    @app.head("/file")
    async def head_file() -> Response:
        return Response(
            headers={"Content-Length": str(len(payload)), "Accept-Ranges": "bytes"}
        )

    @app.get("/file")
    async def get_file() -> Response:
        out.write_bytes(b"created by another process")
        return Response(content=payload, headers={"Content-Length": str(len(payload))})

    async def go() -> int:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            return await download(
                "http://testserver/file",
                out,
                "http://testserver/coord",
                "",
                False,
                "direct",
                True,
                0,
                8,
                8,
                False,
                False,
                3,
                http_client=client,
            )

    assert asyncio.run(go()) == 2
    assert out.read_bytes() == b"created by another process"
    assert part_path_for(out).read_bytes() == payload


def test_empty_download_still_verifies_a_direct_get(
    tmp_path: Path,
    priors_path: Path,
) -> None:
    app = FastAPI()
    calls = {"get": 0}

    @app.head("/empty")
    async def head_empty() -> Response:
        return Response(headers={"Content-Length": "0", "ETag": '"empty"'})

    @app.get("/empty")
    async def get_empty(request: Request) -> Response:
        assert request.headers["if-match"] == '"empty"'
        calls["get"] += 1
        return Response(content=b"", headers={"Content-Length": "0", "ETag": '"empty"'})

    out = tmp_path / "empty.bin"

    async def go() -> int:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            return await download(
                "http://testserver/empty",
                out,
                "http://testserver/coord",
                "",
                False,
                "direct",
                True,
                0,
                None,
                8,
                False,
                False,
                3,
                http_client=client,
                expected_sha256=hashlib.sha256(b"").hexdigest(),
            )

    assert asyncio.run(go()) == 0
    assert out.read_bytes() == b""
    assert calls == {"get": 1}


def test_mesh_resume_from_manifest(
    tmp_path: Path,
    priors_path: Path,
) -> None:
    """Second run completes a partial .part + manifest left from a prior session."""
    payload = _payload()
    expected_sha = hashlib.sha256(payload).hexdigest()
    out = tmp_path / "resume.bin"
    chunk_size = 128 * 1024
    source = SourceInfo(
        final_url="http://testserver/file",
        size=len(payload),
        supports_ranges=True,
    )
    chunks = build_chunks(source.size, chunk_size)
    assert len(chunks) >= 2
    manifest = make_manifest(source, chunk_size, chunks)
    part = part_path_for(out)
    part.parent.mkdir(parents=True, exist_ok=True)
    with open(part, "wb") as f:
        f.truncate(source.size)
        c0 = chunks[0]
        f.seek(c0.start)
        f.write(payload[c0.start : c0.end + 1])
    sha0 = hash_file_range(part, c0.start, c0.end)
    manifest["chunks"][0]["status"] = "done"
    manifest["chunks"][0]["sha256"] = sha0
    manifest["chunks"][0]["completed_at"] = utc_now()
    atomic_write_json(manifest_path_for(out), manifest)

    app = build_mesh_app(payload)
    transport = httpx.ASGITransport(app=app)

    async def go() -> int:
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            follow_redirects=True,
            timeout=30.0,
        ) as client:
            return await download(
                "http://testserver/file",
                out,
                "http://testserver/coord",
                "",
                False,
                "direct",
                True,
                0,
                chunk_size,
                8192,
                False,
                True,
                5,
                use_planner=False,
                peer_registry=PeerRegistry(),
                http_client=client,
            )

    assert asyncio.run(go()) == 0
    assert hashlib.sha256(out.read_bytes()).hexdigest() == expected_sha


def test_mesh_helper_recovers_from_transient_503(
    tmp_path: Path,
    priors_path: Path,
) -> None:
    """One 503 from /h1/fetch is retried; transfer still completes."""
    payload = _payload(256 * 1024)
    expected_sha = hashlib.sha256(payload).hexdigest()
    out = tmp_path / "fault.bin"
    # Probe = 1st fetch; chunks 2 and 3 are next; fail the 3rd once.
    app = build_mesh_app(payload, h1_fail_fetch_once_on_number=3)
    transport = httpx.ASGITransport(app=app)

    async def go() -> int:
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            follow_redirects=True,
            timeout=30.0,
        ) as client:
            return await download(
                "http://testserver/file",
                out,
                "http://testserver/coord",
                "",
                True,
                "helpers",
                True,
                0,
                64 * 1024,
                8192,
                False,
                True,
                5,
                use_planner=False,
                peer_registry=PeerRegistry(),
                http_client=client,
            )

    assert asyncio.run(go()) == 0
    assert hashlib.sha256(out.read_bytes()).hexdigest() == expected_sha
