"""Phase 2.3: prior-aware planning + slow-relay filtering."""

from __future__ import annotations

from pathlib import Path

from slipstream.constants import KIB, MIB
from slipstream.models import DirectProbe, HelperProbe
from slipstream.planner.core import (
    _apply_prior,
    _filter_slow_relays,
    direct_lane_from_probe,
    helper_lane_from_probe,
    plan as planner_plan,
)
from slipstream.planner.models import (
    Direction,
    LaneCapability,
    LaneKind,
    TransferIntent,
)
from slipstream.planner.priors import PriorsStore


def _intent(
    size: int,
    mode: str = "auto",
    source_url: str = "https://example.com/file.bin",
) -> TransferIntent:
    return TransferIntent(
        direction=Direction.DOWNLOAD,
        source_url=source_url,
        target="/tmp/x",
        size_hint=size,
        mode=mode,
    )


def _direct(mbps: float, rtt_ms: float = 100.0) -> DirectProbe:
    return DirectProbe(ok=True, probe_mbps=mbps, first_byte_ms=rtt_ms, score=mbps)


def _helper(url: str, mbps: float, rtt_ms: float = 200.0) -> HelperProbe:
    return HelperProbe(url=url, ok=True, probe_mbps=mbps, fetch_rtt_ms=rtt_ms)


def _cap(kind: LaneKind, mbps: float, rtt_ms: float = 50.0, url: str | None = None) -> LaneCapability:
    return LaneCapability(
        kind=kind,
        label=url or kind.value,
        endpoint=url,
        throughput_mbps=mbps,
        rtt_ms=rtt_ms,
    )


class TestApplyPrior:
    def test_prior_overrides_pessimistic_probe(self, tmp_path: Path) -> None:
        priors = PriorsStore(path=tmp_path / "priors.json")
        priors.update("https://example.com/file.bin", "direct", mbps=50.0, rtt_ms=100.0)
        lane = _cap(LaneKind.DIRECT, mbps=5.0, rtt_ms=100.0)
        merged = _apply_prior(lane, "https://example.com/file.bin", priors)
        assert merged is not None
        # prior 50 * 0.8 = 40 > probe 5; expect ~40
        assert merged.throughput_mbps == 40.0

    def test_probe_wins_when_prior_is_lower(self, tmp_path: Path) -> None:
        priors = PriorsStore(path=tmp_path / "priors.json")
        priors.update("https://example.com/file.bin", "direct", mbps=10.0, rtt_ms=100.0)
        lane = _cap(LaneKind.DIRECT, mbps=100.0)
        merged = _apply_prior(lane, "https://example.com/file.bin", priors)
        assert merged is not None
        assert merged.throughput_mbps == 100.0

    def test_no_prior_returns_original(self, tmp_path: Path) -> None:
        priors = PriorsStore(path=tmp_path / "priors.json")
        lane = _cap(LaneKind.DIRECT, mbps=5.0)
        merged = _apply_prior(lane, "https://example.com/file.bin", priors)
        assert merged is not None
        assert merged.throughput_mbps == 5.0

    def test_extreme_prior_is_bounded_by_current_probe(self, tmp_path: Path) -> None:
        priors = PriorsStore(path=tmp_path / "priors.json")
        priors.update("https://example.com/file.bin", "direct", mbps=2_000.0, rtt_ms=20.0)
        lane = _cap(LaneKind.DIRECT, mbps=10.0, rtt_ms=200.0)
        merged = _apply_prior(lane, "https://example.com/file.bin", priors)
        assert merged is not None
        assert merged.throughput_mbps == 120.0


class TestProbeRamp:
    def test_high_rtt_low_direct_probe_is_lifted_as_lower_bound(self) -> None:
        cap = direct_lane_from_probe(_direct(mbps=5.0, rtt_ms=560.0))
        assert cap is not None
        assert 39.0 < (cap.throughput_mbps or 0.0) < 41.0

    def test_low_rtt_direct_probe_is_not_inflated(self) -> None:
        cap = direct_lane_from_probe(_direct(mbps=80.0, rtt_ms=40.0))
        assert cap is not None
        assert cap.throughput_mbps == 80.0

    def test_helper_uses_bottleneck_of_ramped_relay_and_origin_probes(self) -> None:
        probe = HelperProbe(
            url="https://h.example",
            ok=True,
            probe_mbps=2.9,
            fetch_rtt_ms=234.0,
            origin_probe_mbps=66.4,
            origin_rtt_ms=18.0,
            probe_bytes=256 * KIB,
        )
        cap = helper_lane_from_probe(probe)
        assert 34.0 < (cap.throughput_mbps or 0.0) < 36.0

    def test_large_helper_probe_uses_smaller_ramp_correction(self) -> None:
        probe = HelperProbe(
            url="https://syd.example",
            ok=True,
            probe_mbps=5.7,
            fetch_rtt_ms=1208.0,
            origin_probe_mbps=4.9,
            origin_rtt_ms=763.0,
            probe_bytes=1 * MIB,
        )
        cap = helper_lane_from_probe(probe)
        assert 21.5 < (cap.throughput_mbps or 0.0) < 22.8


class TestFilterSlowRelays:
    def test_drops_relay_dramatically_below_floor(self) -> None:
        """Phase 2.9: the filter is now a 3%-of-direct safety net, not a 20%
        floor. Probes on high-RTT routes are TCP-slow-start-dominated, so
        the probe number is a lower bound on real throughput. The filter
        only catches relays that are egregiously slow relative to direct."""
        direct = _cap(LaneKind.DIRECT, mbps=100.0)
        relays = [
            _cap(LaneKind.REMOTE_HELPER, mbps=50.0, url="fast"),
            _cap(LaneKind.REMOTE_HELPER, mbps=5.0, url="ok"),  # 5% of direct
            _cap(LaneKind.LOCAL_PEER, mbps=1.0, url="too-slow"),  # 1% of direct
        ]
        kept = _filter_slow_relays(direct, relays)
        labels = {r.label for r in kept}
        assert "fast" in labels
        assert "ok" in labels  # 5% passes the 3% floor
        assert "too-slow" not in labels

    def test_keeps_all_when_no_direct(self) -> None:
        relays = [
            _cap(LaneKind.REMOTE_HELPER, mbps=50.0, url="a"),
            _cap(LaneKind.REMOTE_HELPER, mbps=5.0, url="b"),
            _cap(LaneKind.REMOTE_HELPER, mbps=0.5, url="c"),  # 1% of 50 - dropped
        ]
        # With no direct, baseline is the fastest relay (50). Floor is 50 * 0.03 = 1.5.
        kept = _filter_slow_relays(None, relays)
        assert {r.label for r in kept} == {"a", "b"}

    def test_no_relays_returns_empty(self) -> None:
        direct = _cap(LaneKind.DIRECT, mbps=50.0)
        assert _filter_slow_relays(direct, []) == []

    def test_preserves_relays_when_direct_unmeasured(self) -> None:
        direct = LaneCapability(kind=LaneKind.DIRECT, label="direct")  # no throughput
        relays = [_cap(LaneKind.REMOTE_HELPER, mbps=1.0, url="any")]
        # With no direct signal and one relay, keep it.
        kept = _filter_slow_relays(direct, relays)
        assert len(kept) == 1


class TestIntegration:
    def test_loopback_peer_excluded_when_direct_prior_is_fast(
        self, tmp_path: Path
    ) -> None:
        """The scenario: loopback peer probed slow; direct prior says 45 Mbps.

        The peer should get dropped because 1.8 / 45 < 0.2.
        """
        priors = PriorsStore(path=tmp_path / "priors.json")
        priors.update("https://example.com/file.bin", "direct", mbps=45.0, rtt_ms=100.0)
        priors.update(
            "https://example.com/file.bin",
            "helper:http://127.0.0.1:9201",
            mbps=3.7, rtt_ms=500.0,
        )
        direct = _direct(mbps=6.6)  # current pessimistic probe
        peers = [_helper("http://127.0.0.1:9201", mbps=1.8)]

        result = planner_plan(
            intent=_intent(27 * MIB),
            direct_probe=direct,
            helper_probes=[],
            peer_probes=peers,
            priors=priors,
        )
        kinds = [lane.kind for lane in result.chosen.plan.lanes]
        assert kinds == [LaneKind.DIRECT], (
            f"expected direct-only, got {[(lane.kind, lane.label) for lane in result.chosen.plan.lanes]}"
        )

    def test_helpers_mode_still_includes_slow_relays(self, tmp_path: Path) -> None:
        """Explicit helpers mode: respect user's choice, don't filter."""
        priors = PriorsStore(path=tmp_path / "priors.json")
        direct = _direct(mbps=50.0)
        helpers = [_helper("https://slow.example", mbps=1.0)]

        result = planner_plan(
            intent=_intent(27 * MIB, mode="helpers"),
            direct_probe=direct,
            helper_probes=helpers,
            priors=priors,
        )
        kinds = {lane.kind for lane in result.chosen.plan.lanes}
        assert LaneKind.REMOTE_HELPER in kinds

    def test_direct_mode_without_probe_still_has_direct_lane(self, tmp_path: Path) -> None:
        priors = PriorsStore(path=tmp_path / "priors.json")
        result = planner_plan(
            intent=_intent(27 * MIB, mode="direct"),
            direct_probe=None,
            helper_probes=[],
            priors=priors,
        )
        assert [lane.kind for lane in result.chosen.plan.lanes] == [LaneKind.DIRECT]

    def test_large_download_uses_www_normalized_fast_direct_prior(
        self, tmp_path: Path
    ) -> None:
        """Regression for releases.ubuntu.com vs www.releases.ubuntu.com.

        A tiny direct probe can under-measure a high-RTT direct path. If a
        previous transfer proved the bare host is fast, the www alias should
        reuse that prior and reject weak relays.
        """
        priors = PriorsStore(path=tmp_path / "priors.json")
        priors.update(
            "https://releases.ubuntu.com/24.04/ubuntu.iso",
            "direct",
            mbps=100.0,
            rtt_ms=226.0,
        )
        direct = _direct(mbps=10.9, rtt_ms=305.0)
        helpers = [
            _helper("https://h1.example", mbps=11.4, rtt_ms=438.0),
            _helper("https://h2.example", mbps=2.0, rtt_ms=1179.0),
            _helper("https://h3.example", mbps=1.7, rtt_ms=1222.0),
        ]

        result = planner_plan(
            intent=_intent(
                3_405_469_696,
                source_url="https://www.releases.ubuntu.com/24.04/ubuntu.iso",
            ),
            direct_probe=direct,
            helper_probes=helpers,
            priors=priors,
        )

        assert [lane.kind for lane in result.chosen.plan.lanes] == [LaneKind.DIRECT]
