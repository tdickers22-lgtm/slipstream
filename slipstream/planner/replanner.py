"""Live re-planner: watch lanes during transfer, retire bad lanes.

The engine reports per-lane byte counters and elapsed time. After an
observation window (``observe_seconds`` or ``min_chunks_per_lane`` chunks),
the re-planner compares actual per-lane throughput and may:

* retire a lane whose measured throughput is below ``retire_floor_mbps``, or
* retire a lane whose throughput is below ``retire_floor_factor`` times the
  currently fastest lane.

Retirement is advisory: the engine stops dispatching new chunks to the lane
and leaves work-stealing to move remaining chunks elsewhere.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from .models import LaneCapability


@dataclass
class LaneLive:
    """In-flight telemetry for a single lane."""

    lane: LaneCapability
    bytes_done: int = 0
    elapsed_s: float = 0.0
    chunks_done: int = 0
    errors: int = 0
    retired: bool = False

    @property
    def mbps(self) -> float:
        if self.elapsed_s <= 0:
            return 0.0
        return (self.bytes_done * 8) / (self.elapsed_s * 1e6)


@dataclass
class ReplanDecision:
    """Outcome of a single re-plan check."""

    retired: tuple[str, ...] = ()
    reason: str = ""


@dataclass
class ReplannerConfig:
    """Tunables controlling lane retirement.

    Phase 2.5: ``min_chunks_per_lane`` default lowered from 2 to 1, and the
    trigger now compares the *fastest* lane's chunk count rather than
    requiring every lane to clear the threshold. The previous logic made
    the replanner unable to retire stragglers: it waited for the slow lane
    to do work before considering replanning, which is exactly the lane
    we're trying to retire.
    """

    observe_seconds: float = 4.0
    min_chunks_per_lane: int = 1
    retire_floor_mbps: float = 1.0
    retire_floor_factor: float = 0.25
    keep_at_least: int = 1
    chunk_size_bytes: int | None = None
    zero_chunk_grace_factor: float = 3.0
    zero_chunk_grace_floor_s: float = 12.0
    zero_chunk_grace_cap_s: float = 60.0
    direct_takeover_factor: float = 0.75
    direct_takeover_observe_seconds: float = 8.0


class LiveReplanner:
    """Track live lane metrics and decide when to retire lanes."""

    def __init__(self, config: ReplannerConfig | None = None) -> None:
        self.config = config or ReplannerConfig()
        self._started_at = time.monotonic()
        self._lanes: dict[str, LaneLive] = {}

    def register(self, lane: LaneCapability) -> None:
        key = _lane_key(lane)
        if key not in self._lanes:
            self._lanes[key] = LaneLive(lane=lane)

    def record_chunk(
        self, lane: LaneCapability, bytes_done: int, elapsed_s: float, error: bool = False
    ) -> None:
        key = _lane_key(lane)
        state = self._lanes.setdefault(key, LaneLive(lane=lane))
        state.bytes_done += bytes_done
        state.elapsed_s += elapsed_s
        if not error and bytes_done > 0:
            state.chunks_done += 1
        state.errors += 1 if error else 0

    def active_lanes(self) -> list[LaneLive]:
        return [state for state in self._lanes.values() if not state.retired]

    def observed_seconds(self) -> float:
        return time.monotonic() - self._started_at

    def should_replan(self) -> bool:
        observed = self.observed_seconds()
        if observed < self.config.observe_seconds:
            return False
        active = self.active_lanes()
        if len(active) <= self.config.keep_at_least:
            return False
        # Phase 2.5: fire as soon as the *fastest* lane has cleared
        # min_chunks_per_lane. The straggler we want to retire won't
        # complete work during the observe window by definition.
        fastest_ready = max(
            (state.chunks_done for state in active), default=0
        ) >= self.config.min_chunks_per_lane
        if not fastest_ready:
            return False
        return not self._zero_chunk_lanes_still_in_grace(active, observed)

    def decide(self) -> ReplanDecision:
        active = self.active_lanes()
        if len(active) <= self.config.keep_at_least:
            return ReplanDecision(reason="too few active lanes to retire any")

        best = max(active, key=lambda s: s.mbps)
        best_mbps = best.mbps
        if best_mbps <= 0:
            return ReplanDecision(reason="no measured throughput yet")

        retired: list[str] = []
        floor = max(
            self.config.retire_floor_mbps,
            best_mbps * self.config.retire_floor_factor,
        )
        for state in active:
            if state is best:
                continue
            if state.mbps < floor:
                state.retired = True
                retired.append(state.lane.label)

        if not retired:
            return ReplanDecision(reason=f"all lanes within floor ({floor:.1f} Mbps)")
        remaining = len(active) - len(retired)
        if remaining < self.config.keep_at_least:
            # Undo the last retirement(s) to keep at least one lane.
            while len(retired) and remaining < self.config.keep_at_least:
                label = retired.pop()
                for state in active:
                    if state.lane.label == label:
                        state.retired = False
                        break
                remaining += 1
        return ReplanDecision(
            retired=tuple(retired),
            reason=f"retired {len(retired)} lane(s) below {floor:.1f} Mbps",
        )

    def _zero_chunk_lanes_still_in_grace(
        self, active: list[LaneLive], observed_s: float
    ) -> bool:
        """Avoid retiring lanes before their first chunk had time to finish.

        Long downloads use large chunks to amortize setup cost. A high-RTT
        helper can look dead for several seconds while it is simply completing
        its first chunk. The GB Hetzner/Fly run showed that retiring such lanes
        after a single fast-lane chunk can collapse a parallel transfer into a
        single-helper tail.
        """
        if not self.config.chunk_size_bytes:
            return False
        for state in active:
            if state.chunks_done > 0 or state.errors > 0:
                continue
            if observed_s < self._first_chunk_grace_s(state):
                return True
        return False

    def _first_chunk_grace_s(self, state: LaneLive) -> float:
        mbps = state.lane.throughput_mbps or 0.0
        if mbps <= 0:
            expected_s = self.config.zero_chunk_grace_floor_s
        else:
            expected_s = (self.config.chunk_size_bytes * 8) / (mbps * 1e6)
            if state.lane.rtt_ms:
                expected_s += state.lane.rtt_ms / 1000.0
        grace = max(
            self.config.zero_chunk_grace_floor_s,
            expected_s * self.config.zero_chunk_grace_factor,
        )
        return min(self.config.zero_chunk_grace_cap_s, grace)


def _lane_key(lane: LaneCapability) -> str:
    return f"{lane.kind.value}:{lane.endpoint or lane.label}"
