"""Tests for plan generation and selection."""

from __future__ import annotations

from slipstream.constants import MIB
from slipstream.models import DirectProbe, HelperProbe
from slipstream.planner.core import (
    PlannerConfig,
    direct_lane_from_probe,
    horizon_for,
    plan as planner_plan,
    plan_upload,
)
from slipstream.planner.models import Direction, LaneKind, TransferIntent
from slipstream.planner.objective import ObjectiveConfig


def _intent(size: int, mode: str = "auto") -> TransferIntent:
    return TransferIntent(
        direction=Direction.DOWNLOAD,
        source_url="https://example.com/file.bin",
        target="/tmp/x",
        size_hint=size,
        mode=mode,
    )


def _upload_intent(size: int, mode: str = "auto") -> TransferIntent:
    return TransferIntent(
        direction=Direction.UPLOAD,
        source_url="https://receiver.example/put/here",
        target="/tmp/upload.bin",
        size_hint=size,
        mode=mode,
    )


def _helper_probe(label: str, mbps: float, rtt_ms: float = 60.0) -> HelperProbe:
    return HelperProbe(
        url=f"https://{label}.example.com",
        ok=True,
        probe_mbps=mbps,
        fetch_rtt_ms=rtt_ms,
    )


class TestHorizon:
    def test_tiny(self) -> None:
        assert horizon_for(1 * MIB) == "tiny"

    def test_medium(self) -> None:
        assert horizon_for(100 * MIB) == "medium"

    def test_large(self) -> None:
        assert horizon_for(5 * 1024 * MIB) == "large"


class TestPlannerChoice:
    def test_direct_wins_small_file_with_close_mbps(self) -> None:
        direct = DirectProbe(ok=True, probe_mbps=80.0, first_byte_ms=20.0, score=70.0)
        helpers = [_helper_probe("h1", 100.0, rtt_ms=200.0)]
        result = planner_plan(_intent(1 * MIB), direct, helpers)
        kinds = [lane.kind for lane in result.chosen.plan.lanes]
        assert kinds == [LaneKind.DIRECT]

    def test_helpers_win_large_file_slow_direct(self) -> None:
        direct = DirectProbe(ok=True, probe_mbps=10.0, first_byte_ms=200.0, score=5.0)
        helpers = [_helper_probe("h1", 200.0), _helper_probe("h2", 200.0)]
        result = planner_plan(_intent(2 * 1024 * MIB), direct, helpers)
        kinds = [lane.kind for lane in result.chosen.plan.lanes]
        assert LaneKind.REMOTE_HELPER in kinds

    def test_hybrid_wins_medium_file(self) -> None:
        direct = DirectProbe(ok=True, probe_mbps=100.0, first_byte_ms=20.0, score=90.0)
        helpers = [_helper_probe("h1", 200.0), _helper_probe("h2", 150.0)]
        result = planner_plan(_intent(200 * MIB), direct, helpers)
        assert len(result.chosen.plan.lanes) >= 2

    def test_direct_mode_returns_only_direct(self) -> None:
        direct = DirectProbe(ok=True, probe_mbps=100.0, first_byte_ms=20.0, score=90.0)
        helpers = [_helper_probe("h1", 500.0)]
        result = planner_plan(_intent(500 * MIB, mode="direct"), direct, helpers)
        kinds = [lane.kind for lane in result.chosen.plan.lanes]
        assert kinds == [LaneKind.DIRECT]

    def test_mid_speed_direct_probe_is_not_ramp_inflated(self) -> None:
        direct = DirectProbe(ok=True, probe_mbps=41.9, first_byte_ms=198.0, score=41.9)
        lane = direct_lane_from_probe(direct)

        assert lane is not None
        assert lane.throughput_mbps == 41.9

    def test_very_slow_high_rtt_direct_probe_still_gets_ramp_correction(self) -> None:
        direct = DirectProbe(ok=True, probe_mbps=15.4, first_byte_ms=210.0, score=15.4)
        lane = direct_lane_from_probe(direct)

        assert lane is not None
        assert lane.throughput_mbps is not None
        assert 50.0 < lane.throughput_mbps < 60.0

    def test_helpers_mode_ignores_direct(self) -> None:
        direct = DirectProbe(ok=True, probe_mbps=1000.0, first_byte_ms=5.0, score=900.0)
        helpers = [_helper_probe("h1", 10.0)]
        result = planner_plan(_intent(500 * MIB, mode="helpers"), direct, helpers)
        kinds = [lane.kind for lane in result.chosen.plan.lanes]
        assert LaneKind.DIRECT not in kinds
        assert LaneKind.REMOTE_HELPER in kinds

    def test_no_usable_lanes_returns_infeasible(self) -> None:
        result = planner_plan(_intent(10 * MIB), direct_probe=None, helper_probes=[])
        assert result.chosen.expected_seconds == float("inf")

    def test_candidates_include_direct_and_hybrid(self) -> None:
        direct = DirectProbe(ok=True, probe_mbps=100.0, first_byte_ms=20.0, score=80.0)
        helpers = [_helper_probe("h1", 200.0), _helper_probe("h2", 300.0)]
        result = planner_plan(_intent(500 * MIB), direct, helpers)
        rationales = {e.plan.rationale for e in result.candidates}
        assert "direct only" in rationales
        assert any("hybrid" in r for r in rationales)

    def test_horizon_populates_result(self) -> None:
        direct = DirectProbe(ok=True, probe_mbps=100.0, first_byte_ms=20.0, score=80.0)
        result = planner_plan(_intent(1 * MIB), direct, [])
        assert result.horizon == "tiny"

    def test_large_transfer_keeps_hybrid_when_helpers_only_gap_is_large(
        self, monkeypatch, tmp_path
    ) -> None:
        monkeypatch.setenv(
            "SLIPSTREAM_PLANNER_CALIBRATION",
            str(tmp_path / "missing-calibration.json"),
        )
        direct = DirectProbe(
            ok=True,
            probe_mbps=61.37559095602286,
            first_byte_ms=214.7654999862425,
            score=61.37559095602286,
        )
        helpers = [
            _helper_probe("yyz", 50.20232680037048, rtt_ms=118.0595829791855),
            _helper_probe("nrt", 19.55538980763037, rtt_ms=100.0),
            _helper_probe("syd", 19.448159264894922, rtt_ms=100.0),
        ]
        cfg = PlannerConfig(
            objective=ObjectiveConfig(
                parallelism_efficiency=1.0291,
                direct_rate_factor=1.024,
                remote_helper_rate_factor=0.9419,
                lane_rate_cv=0.2062,
            )
        )

        result = planner_plan(_intent(10 * 1024 * MIB), direct, helpers, config=cfg)

        assert result.chosen.plan.rationale == "hybrid: direct + top relays"
        assert LaneKind.DIRECT in {lane.kind for lane in result.chosen.plan.lanes}

    def test_large_transfer_keeps_hybrid_when_direct_override_costs_minutes(
        self, monkeypatch, tmp_path
    ) -> None:
        monkeypatch.setenv(
            "SLIPSTREAM_PLANNER_CALIBRATION",
            str(tmp_path / "missing-calibration.json"),
        )
        direct = DirectProbe(
            ok=True,
            probe_mbps=87.0,
            first_byte_ms=208.0,
            score=87.0,
        )
        helpers = [
            _helper_probe("yyz", 51.5, rtt_ms=121.0),
            _helper_probe("syd", 22.2, rtt_ms=100.0),
            _helper_probe("nrt", 20.8, rtt_ms=100.0),
        ]
        cfg = PlannerConfig(
            objective=ObjectiveConfig(
                parallelism_efficiency=1.0291,
                direct_rate_factor=1.024,
                remote_helper_rate_factor=0.9419,
                lane_rate_cv=0.2062,
            )
        )

        result = planner_plan(_intent(10 * 1024 * MIB), direct, helpers, config=cfg)

        assert result.chosen.plan.rationale == "hybrid: direct + top relays"

    def test_medium_transfer_scores_low_latency_relay_subsets(self) -> None:
        direct = DirectProbe(ok=True, probe_mbps=80.0, first_byte_ms=30.0, score=80.0)
        helpers = [
            _helper_probe("near", 200.0, rtt_ms=50.0),
            _helper_probe("distant", 3.0, rtt_ms=2000.0),
        ]
        cfg = PlannerConfig(max_hybrid_helpers=2)

        result = planner_plan(_intent(300 * MIB), direct, helpers, config=cfg)

        rationales = {candidate.plan.rationale for candidate in result.candidates}
        assert "hybrid: direct + top 1 relay" in rationales
        assert "relays: top 2" in rationales
        labels = [lane.label for lane in result.chosen.plan.lanes]
        assert any("near" in label for label in labels)
        assert not any("distant" in label for label in labels)


class TestPlanUpload:
    def test_direct_mode_single_lane(self) -> None:
        result = plan_upload(_upload_intent(10 * MIB, mode="direct"), [])
        assert len(result.chosen.plan.lanes) == 1
        assert result.chosen.plan.lanes[0].kind == LaneKind.DIRECT

    def test_helpers_mode_prefers_probed_relays(self) -> None:
        helpers = [_helper_probe("h1", 150.0), _helper_probe("h2", 200.0)]
        result = plan_upload(_upload_intent(2 * 1024 * MIB, mode="helpers"), helpers)
        labels = {lane.label for lane in result.chosen.plan.lanes}
        assert any("h1" in lbl or "h2" in lbl for lbl in labels)

    def test_auto_picks_plan(self) -> None:
        helpers = [_helper_probe("h1", 300.0)]
        result = plan_upload(_upload_intent(512 * MIB, mode="auto"), helpers)
        assert result.chosen.expected_seconds < float("inf")

    def test_auto_uses_direct_upload_probe_when_it_wins(self) -> None:
        direct = DirectProbe(ok=True, probe_mbps=500.0, first_byte_ms=20.0, score=400.0)
        helpers = [_helper_probe("h1", 20.0, rtt_ms=120.0)]
        result = plan_upload(
            _upload_intent(512 * MIB, mode="auto"),
            helpers,
            direct_probe=direct,
        )
        assert [lane.kind for lane in result.chosen.plan.lanes] == [LaneKind.DIRECT]
