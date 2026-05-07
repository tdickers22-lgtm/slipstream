"""End-to-end upload tests against the in-process Slipstream receiver."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import httpx

from slipstream.engine.upload import upload_file
from slipstream.manifests.receipts import upload_receipt_path
import slipstream.receiver as receiver_module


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
            response = await client.put(
                "http://receiver/out.bin",
                headers={
                    "Content-Range": f"bytes 0-{len(payload) - 1}/{len(payload)}",
                    "X-Slipstream-Chunk-SHA256": hashlib.sha256(payload).hexdigest(),
                },
                content=payload,
            )
            assert response.status_code == 200
            assert response.json()["status"] == "complete"

    asyncio.run(go())
    assert (receiver_root / "out.bin").read_bytes() == payload
