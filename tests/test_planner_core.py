"""Tests for plan generation and selection."""

from __future__ import annotations

from slipstream.constants import MIB
from slipstream.models import DirectProbe, HelperProbe
from slipstream.planner.core import horizon_for, plan as planner_plan
from slipstream.planner.models import Direction, LaneKind, TransferIntent


def _intent(size: int, mode: str = "auto") -> TransferIntent:
    return TransferIntent(
        direction=Direction.DOWNLOAD,
        source_url="https://example.com/file.bin",
        target="/tmp/x",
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
