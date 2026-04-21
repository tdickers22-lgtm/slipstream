"""Tests for LAN peer discovery primitives and daemon surfacing."""

from __future__ import annotations

from fastapi.testclient import TestClient

import slipstream.daemon as daemon_module
from slipstream.peers.discovery import (
    PeerAdvertisement,
    advertisement_to_json,
    build_advertisement,
    parse_advertisement,
)


def test_advertisement_roundtrip_private_source() -> None:
    payload = build_advertisement(
        "http://192.168.1.20:8001",
        name="office-imac",
        requires_auth=True,
    )
    adv = parse_advertisement(payload, "192.168.1.20")
    assert adv is not None
    assert adv.url == "http://192.168.1.20:8001"
    assert adv.name == "office-imac"
    assert adv.requires_auth is True


def test_advertisement_rejects_public_surprise() -> None:
    payload = build_advertisement("http://8.8.8.8:8001", name="public")
    assert parse_advertisement(payload, "8.8.8.8") is None


def test_daemon_discover_endpoint_uses_discovery(monkeypatch) -> None:
    async def fake_discover_peers(timeout_s: float):
        assert timeout_s == 0.5
        return [
            PeerAdvertisement(
                url="http://192.168.1.50:8001",
                name="peer",
                source="192.168.1.50",
            )
        ]

    monkeypatch.setattr(daemon_module, "discover_peers", fake_discover_peers)
    client = TestClient(daemon_module.app)
    resp = client.get("/peers/discover", params={"timeout_s": 0.5})
    assert resp.status_code == 200
    assert resp.json()["peers"] == [
        advertisement_to_json(
            PeerAdvertisement(
                url="http://192.168.1.50:8001",
                name="peer",
                source="192.168.1.50",
            )
        )
    ]
