"""Tests for the live lane re-planner."""

from __future__ import annotations

import time

from slipstream.constants import MIB
from slipstream.planner.models import LaneCapability, LaneKind
from slipstream.planner.replanner import LiveReplanner, ReplannerConfig


def _lane(label: str, mbps: float | None = None, rtt_ms: float | None = None) -> LaneCapability:
    return LaneCapability(
        kind=LaneKind.REMOTE_HELPER,
        label=label,
        endpoint=f"https://{label}",
        throughput_mbps=mbps,
        rtt_ms=rtt_ms,
    )


def test_does_not_fire_before_observe_window() -> None:
    r = LiveReplanner(ReplannerConfig(observe_seconds=10.0, min_chunks_per_lane=1))
    r.register(_lane("fast"))
    r.register(_lane("slow"))
    r.record_chunk(_lane("fast"), 1_000_000, 1.0)
    r.record_chunk(_lane("slow"), 1_000_000, 1.0)
    assert not r.should_replan()


def test_retires_slow_lane_once_observe_window_passes() -> None:
    r = LiveReplanner(ReplannerConfig(observe_seconds=0.0, min_chunks_per_lane=1, retire_floor_factor=0.5))
    fast = _lane("fast")
    slow = _lane("slow")
    r.register(fast)
    r.register(slow)
    r.record_chunk(fast, 100_000_000, 1.0)
    r.record_chunk(slow, 1_000_000, 1.0)
    time.sleep(0.01)
    assert r.should_replan()
    decision = r.decide()
    assert "slow" in decision.retired
    assert "fast" not in decision.retired


def test_fires_when_only_fast_lane_has_done_chunks() -> None:
    """Phase 2.5 regression: the straggler must not block the trigger."""
    r = LiveReplanner(ReplannerConfig(observe_seconds=0.0, min_chunks_per_lane=1))
    fast = _lane("fast")
    slow = _lane("slow")
    r.register(fast)
    r.register(slow)
    # Only the fast lane has completed any work; the slow lane is stuck
    # on its first chunk (bytes_done via record_chunk still 0).
    r.record_chunk(fast, 50_000_000, 1.0)
    time.sleep(0.01)
    assert r.should_replan(), "trigger must fire when fast lane is ready"
    decision = r.decide()
    assert "slow" in decision.retired


def test_zero_chunk_lane_gets_first_chunk_grace() -> None:
    r = LiveReplanner(
        ReplannerConfig(
            observe_seconds=0.0,
            min_chunks_per_lane=1,
            chunk_size_bytes=16 * MIB,
            zero_chunk_grace_floor_s=12.0,
        )
    )
    fast = _lane("fast", mbps=60.0, rtt_ms=100.0)
    slow = _lane("slow", mbps=20.0, rtt_ms=1000.0)
    r.register(fast)
    r.register(slow)
    r.record_chunk(fast, 16 * MIB, 3.0)

    r._started_at = time.monotonic() - 5.0
    assert not r.should_replan()

    r._started_at = time.monotonic() - 40.0
    assert r.should_replan()
    assert "slow" in r.decide().retired


def test_zero_byte_heartbeat_does_not_count_as_completed_chunk() -> None:
    r = LiveReplanner(
        ReplannerConfig(
            observe_seconds=0.0,
            min_chunks_per_lane=1,
            chunk_size_bytes=16 * MIB,
            zero_chunk_grace_floor_s=12.0,
        )
    )
    fast = _lane("fast", mbps=60.0, rtt_ms=100.0)
    slow = _lane("slow", mbps=20.0, rtt_ms=1000.0)
    r.register(fast)
    r.register(slow)
    r.record_chunk(fast, 16 * MIB, 3.0)
    r.record_chunk(slow, 0, 0.0)

    r._started_at = time.monotonic() - 5.0
    assert not r.should_replan()


def test_keeps_at_least_one_lane() -> None:
    r = LiveReplanner(ReplannerConfig(observe_seconds=0.0, min_chunks_per_lane=1, retire_floor_mbps=1_000_000.0))
    fast = _lane("fast")
    slow = _lane("slow")
    r.register(fast)
    r.register(slow)
    r.record_chunk(fast, 1_000, 1.0)
    r.record_chunk(slow, 500, 1.0)
    time.sleep(0.01)
    decision = r.decide()
    assert len(decision.retired) <= 1
    assert len(r.active_lanes()) >= 1


def test_too_few_lanes_never_retires() -> None:
    r = LiveReplanner(ReplannerConfig(observe_seconds=0.0, min_chunks_per_lane=1, keep_at_least=1))
    only = _lane("only")
    r.register(only)
    r.record_chunk(only, 1_000, 1.0)
    assert r.decide().retired == ()
