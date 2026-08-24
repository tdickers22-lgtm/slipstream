"""Coordinator billing ingest."""

from __future__ import annotations

import json
from unittest import mock

from fastapi.testclient import TestClient
import pytest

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


def test_billing_rejects_negative_bytes(tmp_path, monkeypatch) -> None:
    log = tmp_path / "bill.jsonl"
    monkeypatch.setenv("SLIPSTREAM_BILLING_LOG", str(log))
    response = TestClient(coord_module.app).post(
        "/billing/events",
        json={"bytes": -1, "url_sha256": "b" * 64},
    )
    assert response.status_code == 422
    assert not log.exists()


def test_coordinator_refuses_unauthenticated_public_bind(monkeypatch) -> None:
    monkeypatch.setenv("HOST", "0.0.0.0")
    monkeypatch.delenv("SLIPSTREAM_COORDINATOR_TOKEN", raising=False)
    monkeypatch.delenv("SLIPSTREAM_INSECURE_PUBLIC", raising=False)
    with pytest.raises(RuntimeError, match="without authentication"):
        coord_module.run()
