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
