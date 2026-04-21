"""Coordinator billing ingest."""

from __future__ import annotations

import json
from unittest import mock

from fastapi.testclient import TestClient

import slipstream.coordinator as coord_module


def test_billing_events_appends(tmp_path, monkeypatch) -> None:
    log = tmp_path / "bill.jsonl"
    helpers = tmp_path / "helpers.json"
    helpers.write_text("[]")
    monkeypatch.setenv("SLIPSTREAM_BILLING_LOG", str(log))

    with mock.patch.object(coord_module, "HELPERS_FILE", helpers):
        coord_module._invalidate_helpers_cache()
        client = TestClient(coord_module.app)
        r = client.post(
            "/billing/events",
            json={
                "direction": "download",
                "bytes": 500,
                "url_sha256": "a" * 64,
                "tenant_id": "acme",
            },
        )
        assert r.status_code == 200
        assert log.exists()
        row = json.loads(log.read_text().strip())
        assert row["tenant_id"] == "acme"
        assert row["extra"]["ingest"] == "coordinator"


def test_billing_events_requires_config(tmp_path, monkeypatch) -> None:
    helpers = tmp_path / "helpers.json"
    helpers.write_text("[]")
    monkeypatch.delenv("SLIPSTREAM_BILLING_LOG", raising=False)

    with mock.patch.object(coord_module, "HELPERS_FILE", helpers):
        coord_module._invalidate_helpers_cache()
        client = TestClient(coord_module.app)
        r = client.post(
            "/billing/events",
            json={"bytes": 1, "url_sha256": "b" * 64},
        )
        assert r.status_code == 503
