"""End-to-end upload tests against the in-process Slipstream receiver."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import httpx
import pytest

from slipstream.engine.upload import upload_file
from slipstream.manifests.receipts import upload_receipt_path
import slipstream.receiver as receiver_module


async def _start_session(
    client: httpx.AsyncClient,
    payload: bytes,
    *,
    path: str = "out.bin",
) -> dict[str, str]:
    file_sha256 = hashlib.sha256(payload).hexdigest()
    response = await client.post(
        "http://receiver/_slipstream/upload-session",
        json={"path": path, "size": len(payload), "sha256": file_sha256},
    )
    assert response.status_code == 200
    data = response.json()
    return {
        "X-Slipstream-Upload-ID": data["upload_id"],
        "X-Slipstream-File-SHA256": file_sha256,
    }


def test_content_range_upload_writes_receipt(tmp_path: Path, monkeypatch) -> None:
    payload = b"upload payload" * 1024
    src = tmp_path / "payload.bin"
    src.write_bytes(payload)
    receiver_root = tmp_path / "receiver"
    monkeypatch.setattr(receiver_module, "ROOT", receiver_root)

    async def go() -> int:
        transport = httpx.ASGITransport(app=receiver_module.app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://receiver",
            follow_redirects=True,
            timeout=30.0,
        ) as client:
            return await upload_file(
                src,
                "http://receiver/out.bin",
                "http://coordinator",
                "",
                True,
                "direct",
                True,
                0,
                4096,
                2048,
                5,
                "content-range",
                [],
                "application/octet-stream",
                use_planner=True,
                http_client=client,
                write_receipt=True,
            )

    assert asyncio.run(go()) == 0
    written = receiver_root / "out.bin"
    assert hashlib.sha256(written.read_bytes()).digest() == hashlib.sha256(payload).digest()
    receipt = upload_receipt_path(src, "http://receiver/out.bin")
    assert receipt.exists()
    assert '"operation": "upload"' in receipt.read_text()


def test_bad_duplicate_chunk_does_not_corrupt_completed_range(
    tmp_path: Path, monkeypatch
) -> None:
    payload = b"abcdEFGH"
    receiver_root = tmp_path / "receiver"
    monkeypatch.setattr(receiver_module, "ROOT", receiver_root)

    def digest(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    session_headers: dict[str, str] = {}

    async def put_chunk(
        client: httpx.AsyncClient,
        start: int,
        end: int,
        body: bytes,
        declared_digest: str,
    ) -> httpx.Response:
        return await client.put(
            "http://receiver/out.bin",
            headers={
                "Content-Range": f"bytes {start}-{end}/{len(payload)}",
                "X-Slipstream-Chunk-SHA256": declared_digest,
                **session_headers,
            },
            content=body,
        )

    async def go() -> None:
        transport = httpx.ASGITransport(app=receiver_module.app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://receiver",
            timeout=30.0,
        ) as client:
            session_headers.update(await _start_session(client, payload))
            first = await put_chunk(client, 0, 3, payload[:4], digest(payload[:4]))
            assert first.status_code == 200
            assert first.json()["status"] == "partial"

            bad_retry = await put_chunk(client, 0, 3, b"wxyz", digest(payload[:4]))
            assert bad_retry.status_code == 400

            final = await put_chunk(client, 4, 7, payload[4:], digest(payload[4:]))
            assert final.status_code == 200
            assert final.json()["status"] == "complete"

    asyncio.run(go())
    assert (receiver_root / "out.bin").read_bytes() == payload


def test_corrupt_part_metadata_is_recovered(tmp_path: Path, monkeypatch) -> None:
    payload = b"recovered"
    receiver_root = tmp_path / "receiver"
    receiver_root.mkdir()
    (receiver_root / "out.bin.part.json").write_text("not json")
    monkeypatch.setattr(receiver_module, "ROOT", receiver_root)

    async def go() -> None:
        transport = httpx.ASGITransport(app=receiver_module.app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://receiver",
            timeout=30.0,
        ) as client:
            session_headers = await _start_session(client, payload)
            response = await client.put(
                "http://receiver/out.bin",
                headers={
                    "Content-Range": f"bytes 0-{len(payload) - 1}/{len(payload)}",
                    "X-Slipstream-Chunk-SHA256": hashlib.sha256(payload).hexdigest(),
                    **session_headers,
                },
                content=payload,
            )
            assert response.status_code == 200
            assert response.json()["status"] == "complete"

    asyncio.run(go())
    assert (receiver_root / "out.bin").read_bytes() == payload


def test_ranged_upload_requires_server_session(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(receiver_module, "ROOT", tmp_path / "receiver")

    async def go() -> httpx.Response:
        transport = httpx.ASGITransport(app=receiver_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://receiver") as client:
            return await client.put(
                "http://receiver/out.bin",
                headers={"Content-Range": "bytes 0-3/4"},
                content=b"data",
            )

    assert asyncio.run(go()).status_code == 428


def test_resume_reconciles_when_receiver_lost_state(tmp_path: Path, monkeypatch) -> None:
    payload = b"abcdefgh"
    src = tmp_path / "payload.bin"
    src.write_bytes(payload)
    receiver_root = tmp_path / "receiver"
    monkeypatch.setattr(receiver_module, "ROOT", receiver_root)

    from slipstream.chunking import build_chunks
    from slipstream.manifests.signing import atomic_write_manifest
    from slipstream.manifests.upload import make_upload_manifest, upload_manifest_path_for

    chunks = build_chunks(len(payload), 4)
    manifest = make_upload_manifest(src, "http://receiver/out.bin", 4, chunks)
    manifest["chunks"][0]["status"] = "done"
    manifest["chunks"][0]["sha256"] = hashlib.sha256(payload[:4]).hexdigest()
    manifest_path = upload_manifest_path_for(src, "http://receiver/out.bin")
    atomic_write_manifest(manifest_path, manifest)

    async def go() -> int:
        transport = httpx.ASGITransport(app=receiver_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://receiver") as client:
            return await upload_file(
                src,
                "http://receiver/out.bin",
                "http://coordinator",
                "",
                False,
                "direct",
                True,
                0,
                4,
                2,
                3,
                "content-range",
                [],
                "application/octet-stream",
                http_client=client,
            )

    assert asyncio.run(go()) == 0
    assert (receiver_root / "out.bin").read_bytes() == payload
    assert not manifest_path.exists()


def test_receiver_secret_protects_upload_protocol(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(receiver_module, "ROOT", tmp_path / "receiver")
    monkeypatch.setenv("SLIPSTREAM_RECEIVER_SECRET", "correct-horse")

    async def go() -> tuple[int, int]:
        transport = httpx.ASGITransport(app=receiver_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://receiver") as client:
            denied = await client.options("/out.bin")
            allowed = await client.options(
                "/out.bin", headers={"Authorization": "Bearer correct-horse"}
            )
            return denied.status_code, allowed.status_code

    assert asyncio.run(go()) == (401, 204)


def test_receiver_rejects_oversized_session(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(receiver_module, "ROOT", tmp_path / "receiver")
    monkeypatch.setattr(receiver_module, "MAX_FILE_BYTES", 3)

    async def go() -> int:
        transport = httpx.ASGITransport(app=receiver_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://receiver") as client:
            response = await client.post(
                "/_slipstream/upload-session",
                json={"path": "out.bin", "size": 4, "sha256": hashlib.sha256(b"data").hexdigest()},
            )
            return response.status_code

    assert asyncio.run(go()) == 413


def test_receiver_refuses_unauthenticated_public_bind(monkeypatch) -> None:
    monkeypatch.setenv("HOST", "0.0.0.0")
    monkeypatch.delenv("SLIPSTREAM_RECEIVER_SECRET", raising=False)
    monkeypatch.delenv("SLIPSTREAM_INSECURE_PUBLIC", raising=False)
    with pytest.raises(RuntimeError, match="unauthenticated receiver"):
        receiver_module.run()


def test_concurrent_whole_puts_never_mix_or_share_staging(
    tmp_path: Path, monkeypatch
) -> None:
    receiver_root = tmp_path / "receiver"
    monkeypatch.setattr(receiver_module, "ROOT", receiver_root)
    first = b"a" * 100_000
    second = b"b" * 100_000

    async def go() -> list[int]:
        transport = httpx.ASGITransport(app=receiver_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://receiver") as client:
            responses = await asyncio.gather(
                client.put("/out.bin", content=first),
                client.put("/out.bin", content=second),
            )
            return [response.status_code for response in responses]

    assert asyncio.run(go()) == [200, 200]
    assert (receiver_root / "out.bin").read_bytes() in {first, second}
    assert not list(receiver_root.glob("*.tmp"))
