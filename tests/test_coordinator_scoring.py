"""Tests for coordinator helper ranking."""

from __future__ import annotations

from slipstream.coordinator_scoring import (
    rank_helpers,
    record_helper_outcome,
    record_helper_report,
)


def test_rank_helpers_orders_by_metadata_score() -> None:
    urls = ["https://b.example", "https://a.example"]
    meta = {
        "https://a.example": {"score": 2.0, "successes": 0, "failures": 0},
        "https://b.example": {"score": 1.0, "successes": 0, "failures": 0},
    }
    ranked = rank_helpers(urls, metadata=meta)
    assert [r.url for r in ranked] == ["https://a.example", "https://b.example"]


def test_rank_helpers_reliability_penalizes_failures() -> None:
    urls = ["https://good.example", "https://bad.example"]
    meta = {
        "https://good.example": {"score": 1.0, "successes": 20, "failures": 0},
        "https://bad.example": {"score": 1.0, "successes": 0, "failures": 20},
    }
    ranked = rank_helpers(urls, metadata=meta)
    assert ranked[0].url == "https://good.example"
    assert ranked[0].score > ranked[1].score


def test_rank_helpers_uses_destination_history() -> None:
    urls = ["https://a.example", "https://b.example"]
    meta: dict[str, dict] = {}
    record_helper_outcome(
        meta,
        "https://b.example",
        success=True,
        destination="https://origin.example/file",
        mbps=400.0,
    )
    record_helper_outcome(
        meta,
        "https://a.example",
        success=False,
        destination="https://origin.example/file",
        error="timeout",
    )

    ranked = rank_helpers(urls, destination="https://origin.example/other", metadata=meta)
    assert ranked[0].url == "https://b.example"
    assert "dest_" in ranked[0].reason


def test_rank_helpers_applies_policy_filters_and_asn_hint() -> None:
    urls = ["https://trusted.example", "https://cheap.example", "https://blocked.example"]
    meta = {
        "https://trusted.example": {
            "trusted": True,
            "price_tier": 1,
            "asn": "AS64500",
        },
        "https://cheap.example": {
            "trusted": False,
            "price_tier": 0,
            "asn": "AS64501",
        },
        "https://blocked.example": {
            "trusted": True,
            "blacklisted": True,
            "price_tier": 0,
        },
    }
    ranked = rank_helpers(
        urls,
        metadata=meta,
        trusted_only=True,
        max_price_tier=1,
        client_asn_hint="AS64500",
    )
    assert [r.url for r in ranked] == ["https://trusted.example"]
    assert "asn_hint" in ranked[0].reason


def test_helper_reports_affect_control_plane_ranking() -> None:
    urls = ["https://busy.example", "https://idle.example", "https://down.example"]
    meta: dict[str, dict] = {}
    record_helper_report(meta, "https://busy.example", healthy=True, load=0.95, mbps=400)
    record_helper_report(meta, "https://idle.example", healthy=True, load=0.05, mbps=400)
    record_helper_report(meta, "https://down.example", healthy=False, load=0.0, mbps=1000)

    ranked = rank_helpers(urls, metadata=meta)

    assert [r.url for r in ranked] == ["https://idle.example", "https://busy.example"]
    assert "load=" in ranked[0].reason
