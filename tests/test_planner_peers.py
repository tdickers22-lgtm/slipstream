"""Planner integration tests for LAN peer lanes."""

from __future__ import annotations

from slipstream.constants import MIB
from slipstream.models import DirectProbe, HelperProbe
from slipstream.planner.core import peer_lane_from_probe, plan as planner_plan
from slipstream.planner.models import Direction, LaneKind, TransferIntent


def _intent(size: int, mode: str = "auto") -> TransferIntent:
    return TransferIntent(
        direction=Direction.DOWNLOAD,
        source_url="https://example.com/file.bin",
        target="/tmp/x",
        size_hint=size,
        mode=mode,
    )


def _peer_probe(url: str, effective_mbps: float, rtt_ms: float = 5.0) -> HelperProbe:
    return HelperProbe(
        url=url, ok=True, probe_mbps=effective_mbps,
        fetch_rtt_ms=rtt_ms, origin_rtt_ms=rtt_ms, region="lan-peer",
    )


class TestPeerLaneCapability:
    def test_conversion_marks_kind_local_peer(self) -> None:
        cap = peer_lane_from_probe(_peer_probe("http://127.0.0.1:8001", 80))
        assert cap.kind == LaneKind.LOCAL_PEER
        assert cap.label.startswith("peer:")
        assert cap.endpoint == "http://127.0.0.1:8001"

    def test_conversion_uses_effective_throughput(self) -> None:
        cap = peer_lane_from_probe(_peer_probe("http://a:1", 42))
        assert cap.throughput_mbps == 42


class TestPlannerWithPeers:
    def test_peer_beats_slow_helpers_for_large_files(self) -> None:
        direct = DirectProbe(ok=True, probe_mbps=10.0, first_byte_ms=200.0, score=5.0)
        helpers = [HelperProbe(url="https://h1.example", ok=True, probe_mbps=5.0, fetch_rtt_ms=400.0)]
        peers = [_peer_probe("http://127.0.0.1:8001", 200.0, rtt_ms=5.0)]
        result = planner_plan(_intent(1024 * MIB), direct, helpers, peer_probes=peers)
        kinds = [lane.kind for lane in result.chosen.plan.lanes]
        assert LaneKind.LOCAL_PEER in kinds

    def test_peers_mode_pools_peers_and_helpers(self) -> None:
        helpers = [HelperProbe(url="https://h1.example", ok=True, probe_mbps=200.0, fetch_rtt_ms=50.0)]
        peers = [_peer_probe("http://127.0.0.1:8001", 300.0, rtt_ms=5.0)]
        result = planner_plan(_intent(500 * MIB, mode="helpers"), None, helpers, peer_probes=peers)
        kinds = {lane.kind for lane in result.chosen.plan.lanes}
        assert LaneKind.LOCAL_PEER in kinds or LaneKind.REMOTE_HELPER in kinds

    def test_peer_only_viable_when_no_helpers(self) -> None:
        direct = DirectProbe(ok=True, probe_mbps=20.0, first_byte_ms=100.0, score=15.0)
        peers = [_peer_probe("http://127.0.0.1:8001", 150.0, rtt_ms=5.0)]
        result = planner_plan(_intent(512 * MIB), direct, [], peer_probes=peers)
        kinds = {lane.kind for lane in result.chosen.plan.lanes}
        assert LaneKind.LOCAL_PEER in kinds

    def test_works_with_zero_relays(self) -> None:
        direct = DirectProbe(ok=True, probe_mbps=100.0, first_byte_ms=20.0, score=90.0)
        result = planner_plan(_intent(100 * MIB), direct, [], peer_probes=[])
        kinds = [lane.kind for lane in result.chosen.plan.lanes]
        assert kinds == [LaneKind.DIRECT]

    def test_candidates_include_peer_solo_and_hybrid(self) -> None:
        # Phase 2.6: loopback peers don't get hybrid candidates. Use a
        # non-loopback LAN address so the hybrid path is still exercised.
        direct = DirectProbe(ok=True, probe_mbps=50.0, first_byte_ms=50.0, score=40.0)
        peers = [_peer_probe("http://192.168.1.5:8001", 200.0, rtt_ms=5.0)]
        result = planner_plan(_intent(500 * MIB), direct, [], peer_probes=peers)
        rationales = {e.plan.rationale for e in result.candidates}
        assert any("local_peer solo" in r for r in rationales)
        assert any("hybrid" in r for r in rationales)
