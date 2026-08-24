"""Usage metering JSONL."""

from __future__ import annotations

import json
import hashlib

from slipstream.billing import record_billing_event


def test_record_billing_appends_jsonl(tmp_path, monkeypatch) -> None:
    log = tmp_path / "usage.jsonl"
    monkeypatch.setenv("SLIPSTREAM_BILLING_LOG", str(log))
    monkeypatch.setenv("SLIPSTREAM_TENANT_ID", "t1")
    record_billing_event(
        direction="download",
        bytes_total=1000,
        resource_url="https://example.com/a.bin",
        transfer_id="tr-1",
    )
    line = log.read_text().strip()
    row = json.loads(line)
    assert row["direction"] == "download"
    assert row["bytes"] == 1000
    assert row["tenant_id"] == "t1"
    assert row["transfer_id"] == "tr-1"
    assert len(row["url_sha256"]) == 64


def test_record_billing_hashes_the_redacted_resource(tmp_path, monkeypatch) -> None:
    log = tmp_path / "usage.jsonl"
    monkeypatch.setenv("SLIPSTREAM_BILLING_LOG", str(log))
    record_billing_event(
        direction="download",
        bytes_total=1,
        resource_url="https://user:password@example.com/a.bin?token=secret",
    )
    row = json.loads(log.read_text())
    assert row["url_sha256"] == hashlib.sha256(
        b"https://example.com/a.bin"
    ).hexdigest()


def test_record_billing_skips_without_log(monkeypatch) -> None:
    monkeypatch.delenv("SLIPSTREAM_BILLING_LOG", raising=False)
    record_billing_event(
        direction="upload",
        bytes_total=1,
        resource_url="https://example.com/",
    )
