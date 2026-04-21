"""End-to-end download tests against a fake in-process HTTP mesh.

Blueprint §5: deterministic integration coverage without loopback TCP.
"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import httpx
import pytest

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
