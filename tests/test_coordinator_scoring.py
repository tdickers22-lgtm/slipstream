"""Tests for coordinator helper ranking."""

from __future__ import annotations

from slipstream.coordinator_scoring import rank_helpers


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
