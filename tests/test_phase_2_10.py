"""Phase 2.10: prefer helpers-only over hybrid when direct would straggle."""

from __future__ import annotations

from pathlib import Path

from slipstream.constants import MIB
from slipstream.models import DirectProbe, HelperProbe
from slipstream.planner.core import plan as planner_plan
from slipstream.planner.models import Direction, LaneKind, TransferIntent
from slipstream.planner.priors import PriorsStore


def _intent(size: int, mode: str = "auto") -> TransferIntent:
    return TransferIntent(
        direction=Direction.DOWNLOAD,
        source_url="https://example.com/file.bin",
        target="/tmp/x",
        size_hint=size,
        mode=mode,
    )


def _direct(mbps: float) -> DirectProbe:
    return DirectProbe(ok=True, probe_mbps=mbps, first_byte_ms=100.0, score=mbps)


def _helper(url: str, mbps: float, rtt_ms: float = 100.0) -> HelperProbe:
    return HelperProbe(url=url, ok=True, probe_mbps=mbps, fetch_rtt_ms=rtt_ms)


def test_prefers_helpers_only_when_competitive_with_hybrid(tmp_path: Path) -> None:
    """The RIKEN scenario: direct ~50 Mbps, 3 helpers summing to ~80 Mbps.
    Hybrid looks 30% faster in the estimator but in reality direct
    straggles on contention. Phase 2.10 picks helpers-only instead."""
    priors = PriorsStore(path=tmp_path / "priors.json")
    direct = _direct(mbps=50.0)
    helpers = [
        _helper("https://h1.example", mbps=35.0),
        _helper("https://h2.example", mbps=30.0),
        _helper("https://h3.example", mbps=15.0),
    ]

    result = planner_plan(_intent(134 * MIB), direct, helpers, priors=priors)
    kinds = {lane.kind for lane in result.chosen.plan.lanes}
    assert LaneKind.DIRECT not in kinds, (
        f"expected helpers-only, got {[(lane.kind, lane.label) for lane in result.chosen.plan.lanes]}"
    )


def test_still_picks_hybrid_when_direct_dominates(tmp_path: Path) -> None:
    """When direct is much faster than all helpers combined, hybrid
    (or direct-only) should still win. Contention penalty only kicks in
    when helpers-only is already close to hybrid."""
    priors = PriorsStore(path=tmp_path / "priors.json")
    direct = _direct(mbps=500.0)
    helpers = [_helper("https://h1.example", mbps=10.0)]

    result = planner_plan(_intent(200 * MIB), direct, helpers, priors=priors)
    kinds = [lane.kind for lane in result.chosen.plan.lanes]
    # Either direct-only or hybrid with direct; should NOT be helpers-only.
    assert LaneKind.DIRECT in kinds


def test_keeps_fast_direct_when_relays_do_not_outweigh_it(tmp_path: Path) -> None:
    """A strong direct path should not be replaced by a merely comparable relay pool."""
    priors = PriorsStore(path=tmp_path / "priors.json")
    direct = _direct(mbps=100.0)
    helpers = [
        _helper("https://h1.example", mbps=55.0),
        _helper("https://h2.example", mbps=31.0),
        _helper("https://h3.example", mbps=23.0),
    ]

    result = planner_plan(_intent(3_405_469_696), direct, helpers, priors=priors)

    assert [lane.kind for lane in result.chosen.plan.lanes] == [LaneKind.DIRECT]


def test_no_swap_when_no_helpers_available(tmp_path: Path) -> None:
    priors = PriorsStore(path=tmp_path / "priors.json")
    direct = _direct(mbps=50.0)
    result = planner_plan(_intent(100 * MIB), direct, [], priors=priors)
    kinds = [lane.kind for lane in result.chosen.plan.lanes]
    assert kinds == [LaneKind.DIRECT]


def test_large_long_haul_download_gives_helpers_full_weight(tmp_path: Path) -> None:
    """For large transfers, tiny high-RTT helper probes should not hide
    steady-state helper capacity. Setup/probe overhead is amortized over the
    long body, so the planner should choose the relay pool when the corrected
    lane model says helpers beat direct."""
    priors = PriorsStore(path=tmp_path / "priors.json")
    direct = DirectProbe(ok=True, probe_mbps=5.0, first_byte_ms=640.0, score=5.0)
    helpers = [
        HelperProbe(
            url="https://yyz.example",
            ok=True,
            probe_mbps=3.6,
            fetch_rtt_ms=470.0,
            origin_probe_mbps=2.1,
            origin_rtt_ms=435.0,
        ),
        HelperProbe(
            url="https://nrt.example",
            ok=True,
            probe_mbps=2.5,
            fetch_rtt_ms=410.0,
            origin_probe_mbps=54.0,
            origin_rtt_ms=20.0,
        ),
        HelperProbe(
            url="https://syd.example",
            ok=True,
            probe_mbps=1.9,
            fetch_rtt_ms=1400.0,
            origin_probe_mbps=2.9,
            origin_rtt_ms=315.0,
        ),
    ]

    result = planner_plan(_intent(2 * 1024 * MIB), direct, helpers, priors=priors)
    kinds = [lane.kind for lane in result.chosen.plan.lanes]

    assert LaneKind.DIRECT not in kinds
    assert kinds.count(LaneKind.REMOTE_HELPER) >= 2
