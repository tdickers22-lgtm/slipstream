"""Engine-level tests for peer-aware download paths."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from slipstream.engine.download import _lane_request, _probe_peers
from slipstream.engine.planner_glue import plan_to_engine_lanes
from slipstream.errors import DownloadError
from slipstream.models import Lane
from slipstream.peers.registry import PeerRegistry
from slipstream.planner.models import LaneCapability, LaneKind, PlanCandidate


def test_plan_to_engine_lanes_includes_peer_kind() -> None:
    plan = PlanCandidate(
        lanes=(
            LaneCapability(kind=LaneKind.DIRECT, label="direct"),
            LaneCapability(
                kind=LaneKind.LOCAL_PEER, label="peer:laptop",
                endpoint="http://127.0.0.1:8001", throughput_mbps=200,
                auth_secret="peer-secret",
            ),
        )
    )
    lanes = plan_to_engine_lanes(plan)
    assert [lane.kind for lane in lanes] == ["direct", "peer"]
    assert lanes[1].helper_url == "http://127.0.0.1:8001"
    assert lanes[1].auth_secret == "peer-secret"


def test_lane_request_for_peer_uses_fetch_endpoint() -> None:
    peer = Lane(
        kind="peer",
        label="peer:laptop",
        helper_url="http://127.0.0.1:8001",
        auth_secret="peer-secret",
    )
    url, params, headers, require_206 = _lane_request(
        peer,
        "https://origin/x",
        0,
        1023,
        secret="global-secret",
        source_size=4096,
        source_etag='"v1"',
        source_last_modified="Wed, 22 Apr 2026 00:00:00 GMT",
    )
    assert url.endswith("/fetch")
    assert params == {
        "url": "https://origin/x",
        "start": 0,
        "end": 1023,
        "size": 4096,
        "etag": '"v1"',
        "last_modified": "Wed, 22 Apr 2026 00:00:00 GMT",
    }
    assert headers == {"Authorization": "Bearer peer-secret"}
    assert require_206 is False


def test_lane_request_direct_whole_file_drops_range_header() -> None:
    """Phase 2.7.2: a direct lane pulling the entire file sends a plain GET
    (no Range header, accepts 200 OK) to match curl's wire format. Some
    servers deliver 200 responses faster than 206 partial-content responses."""
    direct = Lane(kind="direct", label="direct")
    url, params, headers, require_206 = _lane_request(
        direct, "https://origin/big.iso", 0, 1000, secret="", whole_file=True
    )
    assert url == "https://origin/big.iso"
    assert params is None
    assert "Range" not in headers
    assert require_206 is False


def test_lane_request_direct_partial_keeps_range_header() -> None:
    """Only the whole-file case drops Range; partial ranges still send it."""
    direct = Lane(kind="direct", label="direct")
    _, _, headers, require_206 = _lane_request(
        direct,
        "https://origin/big.iso",
        100,
        999,
        secret="",
        whole_file=False,
        source_etag='"v1"',
    )
    assert headers["Range"] == "bytes=100-999"
    assert headers["If-Range"] == '"v1"'
    assert require_206 is True


def test_lane_request_uses_last_modified_when_etag_is_weak() -> None:
    direct = Lane(kind="direct", label="direct")
    _, _, headers, _ = _lane_request(
        direct,
        "https://origin/big.iso",
        100,
        999,
        secret="",
        source_etag='W/"v1"',
        source_last_modified="Wed, 22 Apr 2026 00:00:00 GMT",
    )

    assert headers["If-Range"] == "Wed, 22 Apr 2026 00:00:00 GMT"


def test_lane_request_for_peer_without_url_raises() -> None:
    peer = Lane(kind="peer", label="peer:laptop", helper_url=None)
    with pytest.raises(DownloadError):
        _lane_request(peer, "https://origin/x", 0, 1023, secret="")


def test_probe_peers_handles_unreachable_gracefully() -> None:
    registry = PeerRegistry()
    registry.add_url("http://127.0.0.1:1")  # very unlikely to be listening

    async def run() -> None:
        async with httpx.AsyncClient(timeout=2.0) as client:
            probes = await _probe_peers(
                client, registry, "https://origin.example/x", 1024, 256
            )
        assert probes == []

    asyncio.run(run())


def test_probe_peers_empty_registry_returns_empty() -> None:
    async def run() -> None:
        async with httpx.AsyncClient() as client:
            probes = await _probe_peers(
                client, PeerRegistry(), "https://origin.example/x", 1024, 256
            )
        assert probes == []

    asyncio.run(run())


def test_probe_peers_strict_https_policy_skips_http(monkeypatch) -> None:
    monkeypatch.setenv("SLIPSTREAM_REQUIRE_HTTPS_HELPERS", "1")
    registry = PeerRegistry()
    registry.add_url("http://127.0.0.1:8001")

    async def run() -> None:
        async with httpx.AsyncClient() as client:
            probes = await _probe_peers(
                client, registry, "https://origin.example/x", 1024, 256
            )
        assert probes == []

    asyncio.run(run())
