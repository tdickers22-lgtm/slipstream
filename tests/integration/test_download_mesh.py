"""End-to-end download tests against a fake in-process HTTP mesh.

Blueprint §5: deterministic integration coverage without loopback TCP.
"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import httpx
import pytest

from slipstream.engine.download import download
from slipstream.peers.auth import PeerCredential
from slipstream.peers.registry import PeerRegistry
from slipstream.telemetry import NullEmitter, set_emitter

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
