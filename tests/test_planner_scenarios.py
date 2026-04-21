"""Deterministic planner-quality scenarios from the v2 blueprint."""

from __future__ import annotations

from slipstream.constants import MIB
from slipstream.models import DirectProbe, HelperProbe
from slipstream.planner.core import plan, plan_upload
from slipstream.planner.models import DeviceContext, Direction, LaneKind, TransferIntent


def _intent(size: int, mode: str = "auto", direction: Direction = Direction.DOWNLOAD) -> TransferIntent:
    return TransferIntent(
        direction=direction,
        source_url="https://origin.example/file",
        target="/tmp/out",
        size_hint=size,
        mode=mode,
    )


def _direct(mbps: float, rtt: float = 20.0) -> DirectProbe:
    return DirectProbe(ok=True, probe_mbps=mbps, first_byte_ms=rtt, score=mbps)


def _helper(url: str, mbps: float, rtt: float = 60.0) -> HelperProbe:
    return HelperProbe(
        url=url,
        ok=True,
        probe_mbps=mbps,
        fetch_rtt_ms=rtt,
        origin_rtt_ms=rtt,
        score=mbps,
    )


def test_tiny_transfer_prefers_low_overhead_direct() -> None:
    result = plan(
        _intent(1 * MIB),
        _direct(50.0, rtt=10.0),
        [_helper("https://far-helper.example", 200.0, rtt=250.0)],
    )
    assert [lane.kind for lane in result.chosen.plan.lanes] == [LaneKind.DIRECT]
    assert result.horizon == "tiny"


def test_large_transfer_prefers_relay_when_direct_is_weak() -> None:
    result = plan(
        _intent(1024 * MIB),
        _direct(5.0, rtt=40.0),
        [_helper("https://near-source.example", 150.0, rtt=35.0)],
    )
    kinds = [lane.kind for lane in result.chosen.plan.lanes]
    assert LaneKind.REMOTE_HELPER in kinds
    assert result.chosen.expected_seconds < 120.0


def test_local_peer_is_viable_when_no_remote_helpers() -> None:
    peer = _helper("http://192.168.1.30:8001", 180.0, rtt=5.0)
    result = plan(_intent(512 * MIB), _direct(20.0, rtt=30.0), [], peer_probes=[peer])
    assert any(lane.kind == LaneKind.LOCAL_PEER for lane in result.chosen.plan.lanes)


def test_upload_planner_respects_uplink_cap() -> None:
    device = DeviceContext(hostname="h", os="test", uplink_cap_mbps=25.0)
    result = plan_upload(
        _intent(512 * MIB, direction=Direction.UPLOAD),
        [_helper("https://relay.example", 500.0, rtt=25.0)],
        direct_probe=_direct(200.0, rtt=20.0),
        device=device,
    )
    assert result.chosen.expected_seconds > 150.0
    assert result.chosen.expected_seconds < 250.0
