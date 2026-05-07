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


def test_large_long_haul_download_requires_a_real_relay_leg(tmp_path: Path) -> None:
    """A strong helper-origin probe is not enough when the relay leg is weak.

    Real RIKEN/OVH runs showed helpers can be near the source but still slow
    back to this laptop. In that case, auto mode should avoid helper-only until
    the relay leg or priors prove the helper path is actually faster.
    """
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

    assert kinds == [LaneKind.DIRECT]


def test_medium_download_keeps_direct_when_relay_leg_is_too_weak(tmp_path: Path) -> None:
    """Regression for real OVH/RIKEN benchmarks that were slower than curl."""
    priors = PriorsStore(path=tmp_path / "priors.json")
    direct = DirectProbe(ok=True, probe_mbps=7.5, first_byte_ms=300.0, score=7.5)
    helpers = [
        HelperProbe(
            url="https://nrt.example",
            ok=True,
            probe_mbps=2.8,
            fetch_rtt_ms=600.0,
            origin_probe_mbps=20.0,
            origin_rtt_ms=300.0,
        ),
        HelperProbe(
            url="https://yyz.example",
            ok=True,
            probe_mbps=3.0,
            fetch_rtt_ms=120.0,
            origin_probe_mbps=20.0,
            origin_rtt_ms=120.0,
        ),
        HelperProbe(
            url="https://syd.example",
            ok=True,
            probe_mbps=2.0,
            fetch_rtt_ms=1000.0,
            origin_probe_mbps=15.0,
            origin_rtt_ms=500.0,
        ),
    ]

    result = planner_plan(_intent(100 * MIB), direct, helpers, priors=priors)

    assert [lane.kind for lane in result.chosen.plan.lanes] == [LaneKind.DIRECT]


def test_medium_download_keeps_direct_when_helper_priors_are_only_slightly_better(
    tmp_path: Path,
) -> None:
    """Per-lane helper priors should not overpower a weak current relay probe."""
    source_url = "https://riken.example/file.bin"
    priors = PriorsStore(path=tmp_path / "priors.json")
    priors.update(source_url, "direct", mbps=42.5, rtt_ms=300.0)
    priors.update(source_url, "helper:https://nrt.example", mbps=32.5, rtt_ms=600.0)
    priors.update(source_url, "helper:https://yyz.example", mbps=18.7, rtt_ms=120.0)
    priors.update(source_url, "helper:https://syd.example", mbps=11.6, rtt_ms=1000.0)
    intent = TransferIntent(
        direction=Direction.DOWNLOAD,
        source_url=source_url,
        target="/tmp/x",
        size_hint=134 * MIB,
        mode="auto",
    )
    direct = DirectProbe(ok=True, probe_mbps=4.8, first_byte_ms=300.0, score=4.8)
    helpers = [
        HelperProbe(
            url="https://nrt.example",
            ok=True,
            probe_mbps=3.1,
            fetch_rtt_ms=600.0,
            origin_probe_mbps=67.0,
            origin_rtt_ms=20.0,
        ),
        HelperProbe(
            url="https://yyz.example",
            ok=True,
            probe_mbps=3.7,
            fetch_rtt_ms=120.0,
            origin_probe_mbps=20.0,
            origin_rtt_ms=120.0,
        ),
        HelperProbe(
            url="https://syd.example",
            ok=True,
            probe_mbps=2.2,
            fetch_rtt_ms=1000.0,
            origin_probe_mbps=20.0,
            origin_rtt_ms=500.0,
        ),
    ]

    result = planner_plan(intent, direct, helpers, priors=priors)

    assert [lane.kind for lane in result.chosen.plan.lanes] == [LaneKind.DIRECT]
