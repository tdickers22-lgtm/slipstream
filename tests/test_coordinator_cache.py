"""Coordinator helpers.json cache behavior."""

from __future__ import annotations

import json
from unittest import mock

import pytest
from fastapi import HTTPException

import slipstream.coordinator as coord_module
from fastapi.testclient import TestClient


def test_load_helpers_bad_json_raises_and_clears_stale_cache(tmp_path) -> None:
    f = tmp_path / "helpers.json"
    f.write_text(json.dumps(["https://ok.example/h"]))

    with mock.patch.object(coord_module, "HELPERS_FILE", f):
        coord_module._invalidate_helpers_cache()
        assert coord_module.load_helpers() == ["https://ok.example/h"]

        f.write_text("{")
        with pytest.raises(HTTPException):
            coord_module.load_helpers()
        assert coord_module._HELPERS_CACHE[0] is None

        f.write_text(json.dumps(["https://fixed.example/h"]))
        assert coord_module.load_helpers() == ["https://fixed.example/h"]


def test_helper_outcome_endpoint_persists_metadata(tmp_path, monkeypatch) -> None:
    helpers = tmp_path / "helpers.json"
    metadata = tmp_path / "metadata.json"
    helpers.write_text(json.dumps(["https://h1.example", "https://h2.example"]))
    monkeypatch.setenv("SLIPSTREAM_HELPER_METADATA", str(metadata))

    with mock.patch.object(coord_module, "HELPERS_FILE", helpers):
        coord_module._invalidate_helpers_cache()
        coord_module._METADATA_CACHE = ("", {})
        client = TestClient(coord_module.app)
        resp = client.post(
            "/helpers/outcomes",
            json={
                "url": "https://h2.example",
                "success": True,
                "destination": "https://origin.example/file",
                "mbps": 500.0,
            },
        )
        assert resp.status_code == 200
        assert metadata.exists()

        recs = client.get(
            "/helpers/recommendations",
            params={"destination": "https://origin.example/other"},
        ).json()["recommendations"]
        assert recs[0]["url"] == "https://h2.example"


def test_helpers_endpoint_policy_filters(tmp_path, monkeypatch) -> None:
    helpers = tmp_path / "helpers.json"
    metadata = tmp_path / "metadata.json"
    helpers.write_text(json.dumps(["https://trusted.example", "https://other.example"]))
    metadata.write_text(
        json.dumps(
            {
                "https://trusted.example": {"trusted": True, "price_tier": 1},
                "https://other.example": {"trusted": False, "price_tier": 0},
            }
        )
    )
    monkeypatch.setenv("SLIPSTREAM_HELPER_METADATA", str(metadata))

    with mock.patch.object(coord_module, "HELPERS_FILE", helpers):
        coord_module._invalidate_helpers_cache()
        coord_module._METADATA_CACHE = ("", {})
        client = TestClient(coord_module.app)
        resp = client.get("/helpers", params={"trusted_only": True, "max_price_tier": 1})
        assert resp.status_code == 200
        assert resp.json()["helpers"] == ["https://trusted.example"]


def test_helper_report_endpoint_persists_control_plane_metadata(tmp_path, monkeypatch) -> None:
    helpers = tmp_path / "helpers.json"
    metadata = tmp_path / "metadata.json"
    helpers.write_text(json.dumps(["https://h1.example", "https://h2.example"]))
    monkeypatch.setenv("SLIPSTREAM_HELPER_METADATA", str(metadata))
    monkeypatch.setenv("SLIPSTREAM_COORDINATOR_TOKEN", "secret")

    with mock.patch.object(coord_module, "HELPERS_FILE", helpers):
        coord_module._invalidate_helpers_cache()
        coord_module._METADATA_CACHE = ("", {})
        client = TestClient(coord_module.app)
        denied = client.post(
            "/helpers/reports",
            json={"url": "https://h1.example", "region": "iad"},
        )
        assert denied.status_code == 401
        denied_outcome = client.post(
            "/helpers/outcomes",
            json={"url": "https://h1.example", "success": True},
        )
        assert denied_outcome.status_code == 401

        resp = client.post(
            "/helpers/reports",
            headers={"Authorization": "Bearer secret"},
            json={
                "url": "https://h1.example",
                "region": "iad",
                "provider": "hetzner",
                "asn": "AS64500",
                "trusted": True,
                "load": 0.1,
                "mbps": 250.0,
            },
        )
        assert resp.status_code == 200

        recs = client.get("/helpers/recommendations").json()["recommendations"]
        assert recs[0]["url"] == "https://h1.example"
        assert recs[0]["metadata"]["provider"] == "hetzner"
        assert recs[0]["metadata"]["trusted"] is True
