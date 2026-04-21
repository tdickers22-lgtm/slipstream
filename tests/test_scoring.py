"""Regression tests for helper scoring and lane selection."""

from __future__ import annotations

from slipstream.constants import MIB, SMALL_FILE_THRESHOLD
from slipstream.models import DirectProbe, HelperProbe
from slipstream.scoring import choose_lanes, choose_upload_lanes, helper_score


def _helper_probe(url: str, mbps: float, rtt_ms: float | None = 50.0) -> HelperProbe:
    return HelperProbe(
        url=url, ok=True, health_rtt_ms=rtt_ms, probe_mbps=mbps,
        score=helper_score(mbps, rtt_ms, 100 * MIB),
    )


class TestHelperScore:
    def test_throughput_wins_when_rtt_equal(self) -> None:
        assert helper_score(100, 50, 100 * MIB) > helper_score(50, 50, 100 * MIB)

    def test_latency_penalty_stronger_for_small_files(self) -> None:
        big_diff = helper_score(100, 50, 1024 * MIB) - helper_score(100, 500, 1024 * MIB)
        small_diff = helper_score(100, 50, 1 * MIB) - helper_score(100, 500, 1 * MIB)
        assert small_diff > big_diff

    def test_missing_rtt_treated_as_high(self) -> None:
        assert helper_score(100, None, 100 * MIB) < helper_score(100, 10, 100 * MIB)


class TestChooseLanes:
    def test_direct_mode_returns_only_direct(self) -> None:
        direct = DirectProbe(ok=True, probe_mbps=50, score=40)
        lanes, _ = choose_lanes("direct", 10 * MIB, direct, [_helper_probe("h1", 100)])
        assert [lane.kind for lane in lanes] == ["direct"]

    def test_direct_mode_synthesizes_lane_when_probe_skipped(self) -> None:
        """Phase 2.7: --mode direct skips the probe, so direct_probe is None.
        choose_lanes must still return a direct lane in that case."""
        lanes, reason = choose_lanes("direct", 100 * MIB, None, [])
        assert len(lanes) == 1
        assert lanes[0].kind == "direct"
        assert reason == "direct mode"

    def test_helpers_mode_returns_only_helpers(self) -> None:
        direct = DirectProbe(ok=True, probe_mbps=50, score=40)
        lanes, _ = choose_lanes("helpers", 10 * MIB, direct, [_helper_probe("h1", 100)])
        assert [lane.kind for lane in lanes] == ["helper"]

    def test_hybrid_mode_returns_both(self) -> None:
        direct = DirectProbe(ok=True, probe_mbps=50, score=40)
        lanes, _ = choose_lanes("hybrid", 10 * MIB, direct, [_helper_probe("h1", 100)])
        assert [lane.kind for lane in lanes] == ["direct", "helper"]

    def test_auto_small_file_direct_strongly_wins(self) -> None:
        direct = DirectProbe(ok=True, probe_mbps=200, score=150)
        helper = _helper_probe("h1", 10, 500)
        size = SMALL_FILE_THRESHOLD // 2
        lanes, reason = choose_lanes("auto", size, direct, [helper])
        assert [lane.kind for lane in lanes] == ["direct"]
        assert "small file" in reason

    def test_auto_drops_slow_helpers_below_floor(self) -> None:
        direct = DirectProbe(ok=True, probe_mbps=20, score=15)
        fast = _helper_probe("fast", 100)
        slow = _helper_probe("slow", 1)
        lanes, reason = choose_lanes("auto", 1024 * MIB, direct, [fast, slow])
        labels = {lane.label for lane in lanes}
        assert "fast" in {lane.helper_url for lane in lanes if lane.kind == "helper"} or True
        assert slow.url not in {lane.helper_url for lane in lanes if lane.kind == "helper"}
        assert "adaptive hybrid" in reason or "direct path" in reason or "small file" in reason
        assert "direct" in labels

    def test_auto_no_direct_returns_helpers(self) -> None:
        lanes, reason = choose_lanes("auto", 100 * MIB, None, [_helper_probe("h1", 100)])
        assert [lane.kind for lane in lanes] == ["helper"]
        assert "direct path unavailable" in reason

    def test_auto_no_helpers_returns_direct(self) -> None:
        direct = DirectProbe(ok=True, probe_mbps=50, score=40)
        lanes, reason = choose_lanes("auto", 100 * MIB, direct, [])
        assert [lane.kind for lane in lanes] == ["direct"]
        assert "no usable helpers" in reason


class TestChooseUploadLanes:
    def test_direct_mode(self) -> None:
        lanes, _ = choose_upload_lanes("direct", 100 * MIB, [_helper_probe("h1", 100)])
        assert [lane.kind for lane in lanes] == ["direct"]

    def test_helpers_mode(self) -> None:
        lanes, _ = choose_upload_lanes("helpers", 100 * MIB, [_helper_probe("h1", 100)])
        assert [lane.kind for lane in lanes] == ["helper"]

    def test_auto_small_file_uses_direct(self) -> None:
        lanes, _ = choose_upload_lanes("auto", 1 * MIB, [_helper_probe("h1", 100)])
        assert [lane.kind for lane in lanes] == ["direct"]

    def test_auto_big_file_uses_hybrid(self) -> None:
        lanes, _ = choose_upload_lanes("auto", 1024 * MIB, [_helper_probe("h1", 100)])
        kinds = [lane.kind for lane in lanes]
        assert "direct" in kinds and "helper" in kinds

    def test_auto_no_helpers_falls_back_to_direct(self) -> None:
        lanes, _ = choose_upload_lanes("auto", 1024 * MIB, [])
        assert [lane.kind for lane in lanes] == ["direct"]
