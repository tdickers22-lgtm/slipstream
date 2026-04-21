"""Phase 2.6: cache-aware priors + loopback-peer hybrid exclusion."""

from __future__ import annotations

from pathlib import Path

import pytest

from slipstream.constants import MIB
from slipstream.engine.planner_glue import update_priors_from_lanes
from slipstream.models import DirectProbe, HelperProbe, Lane
from slipstream.planner.core import (
    _is_loopback_endpoint,
    peer_lane_from_probe,
    plan as planner_plan,
)
from slipstream.planner.models import Direction, LaneCapability, LaneKind, TransferIntent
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
    return DirectProbe(ok=True, probe_mbps=mbps, first_byte_ms=50.0, score=mbps)


def _peer(url: str, mbps: float, rtt_ms: float = 5.0) -> HelperProbe:
    return HelperProbe(url=url, ok=True, probe_mbps=mbps, fetch_rtt_ms=rtt_ms, region="lan-peer")


class TestLoopbackDetection:
    @pytest.mark.parametrize(
        "url,expected",
        [
            ("http://127.0.0.1:9201", True),
            ("http://127.0.1.1:8080", True),
            ("http://localhost:9201", True),
            ("http://[::1]:9201", True),
            ("http://169.254.10.1:9201", True),
            ("http://192.168.1.5:9201", False),
            ("http://10.0.0.5:9201", False),
            ("https://helper.example.com", False),
            ("", False),
            (None, False),
        ],
    )
    def test_detection_cases(self, url: str | None, expected: bool) -> None:
        assert _is_loopback_endpoint(url) is expected


class TestLoopbackPeerNotInHybrid:
    def test_loopback_peer_excluded_from_hybrid_plan(self) -> None:
        """Regression: the user's loopback peer halved direct's throughput
        by sharing the ISP. The planner now refuses to build a hybrid plan
        that pairs direct with a loopback peer."""
        direct = _direct(mbps=50.0)
        loopback_peer = _peer("http://127.0.0.1:9201", mbps=40.0)
        result = planner_plan(_intent(200 * MIB), direct, [], peer_probes=[loopback_peer])
        # The chosen plan should NOT be "direct + loopback peer".
        for lane in result.chosen.plan.lanes:
            if lane.kind == LaneKind.LOCAL_PEER:
                assert "loopback" not in lane.tags or result.chosen.plan.lanes == (lane,), (
                    "loopback peer should only appear in peer-solo plans, "
                    "never alongside direct in a hybrid"
                )

    def test_nonloopback_peer_still_included_in_hybrid(self) -> None:
        direct = _direct(mbps=20.0)
        lan_peer = _peer("http://192.168.1.5:8001", mbps=100.0)
        result = planner_plan(_intent(200 * MIB), direct, [], peer_probes=[lan_peer])
        kinds = [lane.kind for lane in result.chosen.plan.lanes]
        assert LaneKind.LOCAL_PEER in kinds

    def test_peer_lane_carries_loopback_tag(self) -> None:
        cap = peer_lane_from_probe(_peer("http://127.0.0.1:9201", mbps=50.0))
        assert "loopback" in cap.tags

    def test_remote_peer_does_not_get_loopback_tag(self) -> None:
        cap = peer_lane_from_probe(_peer("http://192.168.1.5:9201", mbps=50.0))
        assert "loopback" not in cap.tags


class TestCacheAwarePriors:
    def test_all_cache_lane_does_not_update_prior(self, tmp_path: Path) -> None:
        priors = PriorsStore(path=tmp_path / "priors.json")
        cap = LaneCapability(
            kind=LaneKind.LOCAL_PEER, label="peer:h", endpoint="http://127.0.0.1:1",
            throughput_mbps=10.0, rtt_ms=5.0,
        )
        lane = Lane(
            kind="peer", label="peer:h", helper_url="http://127.0.0.1:1",
            bytes_done=100_000_000, elapsed_s=1.0,
            cache_hits=1, cache_bytes=100_000_000, cache_elapsed_s=1.0,
        )
        update_priors_from_lanes(priors, "https://x.example/f", [lane], (cap,))
        assert priors.get("https://x.example/f", "helper:http://127.0.0.1:1") is None

    def test_partial_cache_uses_non_cache_portion(self, tmp_path: Path) -> None:
        priors = PriorsStore(path=tmp_path / "priors.json")
        cap = LaneCapability(
            kind=LaneKind.LOCAL_PEER, label="peer:h", endpoint="http://127.0.0.1:1",
            throughput_mbps=10.0, rtt_ms=5.0,
        )
        # 100 MB total / 10 s total = 80 Mbps raw.
        # But 50 MB was cache (served in 0.1 s).
        # Real fetch: 50 MB in 9.9 s = 40.4 Mbps.
        lane = Lane(
            kind="peer", label="peer:h", helper_url="http://127.0.0.1:1",
            bytes_done=100_000_000, elapsed_s=10.0,
            cache_hits=1, cache_bytes=50_000_000, cache_elapsed_s=0.1,
        )
        update_priors_from_lanes(priors, "https://x.example/f", [lane], (cap,))
        prior = priors.get("https://x.example/f", "helper:http://127.0.0.1:1")
        assert prior is not None
        assert 35 < prior.mbps < 45, f"expected ~40 Mbps from non-cache portion, got {prior.mbps}"

    def test_non_cache_mbps_property(self) -> None:
        lane = Lane(
            kind="peer", label="x",
            bytes_done=100_000_000, elapsed_s=10.0,
            cache_bytes=50_000_000, cache_elapsed_s=0.1,
        )
        assert 35 < lane.non_cache_mbps < 45

    def test_non_cache_mbps_zero_when_all_cache(self) -> None:
        lane = Lane(
            kind="peer", label="x",
            bytes_done=100_000_000, elapsed_s=1.0,
            cache_bytes=100_000_000, cache_elapsed_s=1.0,
        )
        assert lane.non_cache_mbps == 0.0
