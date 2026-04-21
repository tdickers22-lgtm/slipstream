"""Completion-time objective function and helpers.

The planner picks the plan with the lowest estimated ``T_total``:

* ``T_start``     - time to first byte (parallel lane startup, bounded by the
                    slowest needed lane's first-byte RTT)
* ``T_steady``    - size / combined_throughput, with combined_throughput
                    capped by any known device downlink ceiling
* ``T_finalize``  - constant finalization cost (hash, rename, manifest close)

Throughput is modeled in **megabits per second**. RTT is in **milliseconds**.
Size is in **bytes**. All time outputs are in **seconds**.
"""

from __future__ import annotations

from dataclasses import dataclass

from .models import DeviceContext, Direction, LaneCapability, LaneKind, PlanCandidate, PlanEstimate

DEFAULT_FINALIZE_SECONDS = 0.1
DEFAULT_UNKNOWN_MBPS = 5.0
DEFAULT_UNKNOWN_RTT_MS = 500.0
PARALLELISM_EFFICIENCY = 0.9  # real-world lane stacking never gets 100% sum.
DIRECT_CONTENTION_PENALTY = 0.5
# Blueprint sidenote: small penalty for each *additional* remote/peer relay
# beyond the first, so the planner does not add relays for negligible gain.
DEFAULT_ENERGY_PENALTY_S = 0.03


@dataclass
class ObjectiveConfig:
    """Tunables controlling the completion-time objective."""

    finalize_seconds: float = DEFAULT_FINALIZE_SECONDS
    unknown_mbps: float = DEFAULT_UNKNOWN_MBPS
    unknown_rtt_ms: float = DEFAULT_UNKNOWN_RTT_MS
    parallelism_efficiency: float = PARALLELISM_EFFICIENCY
    # In mixed direct+relay plans, direct often under-delivers versus probe
    # due to shared-downlink contention and TCP slow-start interaction.
    direct_contention_penalty: float = DIRECT_CONTENTION_PENALTY
    energy_penalty_s: float = DEFAULT_ENERGY_PENALTY_S


def estimate_plan(
    plan: PlanCandidate,
    size_bytes: int,
    device: DeviceContext | None = None,
    config: ObjectiveConfig | None = None,
    direction: Direction = Direction.DOWNLOAD,
) -> PlanEstimate:
    """Return a :class:`PlanEstimate` for ``plan`` assuming ``size_bytes``."""
    cfg = config or ObjectiveConfig()
    if not plan.lanes:
        return PlanEstimate(
            plan=plan,
            expected_seconds=float("inf"),
            confidence=0.0,
            breakdown={"reason": 0.0},
        )

    t_start = _startup_seconds(plan.lanes, cfg)
    t_steady = _steady_seconds(plan.lanes, size_bytes, device, cfg, direction=direction)
    t_final = cfg.finalize_seconds
    t_energy = _energy_seconds(plan.lanes, cfg)

    expected = t_start + t_steady + t_final + t_energy
    confidence = _confidence(plan.lanes)
    return PlanEstimate(
        plan=plan,
        expected_seconds=expected,
        confidence=confidence,
        breakdown={
            "start_s": t_start,
            "steady_s": t_steady,
            "finalize_s": t_final,
            "energy_s": t_energy,
        },
    )


def _startup_seconds(lanes: tuple[LaneCapability, ...], cfg: ObjectiveConfig) -> float:
    """Parallel lane startup: bounded by the slowest needed lane's first byte."""
    worst_rtt_ms = 0.0
    worst_setup = 0.0
    for lane in lanes:
        rtt = lane.rtt_ms if lane.rtt_ms is not None else cfg.unknown_rtt_ms
        worst_rtt_ms = max(worst_rtt_ms, rtt)
        worst_setup = max(worst_setup, lane.setup_cost_s)
    return worst_rtt_ms / 1000.0 + worst_setup


def _steady_seconds(
    lanes: tuple[LaneCapability, ...],
    size_bytes: int,
    device: DeviceContext | None,
    cfg: ObjectiveConfig,
    direction: Direction = Direction.DOWNLOAD,
) -> float:
    """Sum lane throughputs with diminishing returns and device cap."""
    has_direct = any(lane.kind == LaneKind.DIRECT for lane in lanes)
    is_mixed_plan = has_direct and len(lanes) > 1
    mbps_sum = 0.0
    for lane in lanes:
        lane_mbps = lane.throughput_mbps if lane.throughput_mbps is not None else cfg.unknown_mbps
        if is_mixed_plan and lane.kind == LaneKind.DIRECT:
            lane_mbps *= cfg.direct_contention_penalty
        mbps_sum += lane_mbps
    effective = mbps_sum * cfg.parallelism_efficiency
    if device:
        cap: float | None = None
        if direction == Direction.DOWNLOAD and device.downlink_cap_mbps:
            cap = device.downlink_cap_mbps
        elif direction == Direction.UPLOAD and device.uplink_cap_mbps:
            cap = device.uplink_cap_mbps
        if cap is not None:
            effective = min(effective, cap)
    if effective <= 0:
        return float("inf")
    bits = size_bytes * 8
    return bits / (effective * 1e6)


def _energy_seconds(lanes: tuple[LaneCapability, ...], cfg: ObjectiveConfig) -> float:
    """Extra relays beyond the first incur a small planning-time penalty."""
    relay_count = sum(
        1
        for lane in lanes
        if lane.kind in (LaneKind.REMOTE_HELPER, LaneKind.LOCAL_PEER)
    )
    extra = max(0, relay_count - 1)
    return cfg.energy_penalty_s * extra


def _confidence(lanes: tuple[LaneCapability, ...]) -> float:
    """Rough confidence: fraction of lanes with both measured RTT + throughput."""
    if not lanes:
        return 0.0
    measured = sum(
        1 for lane in lanes if lane.throughput_mbps is not None and lane.rtt_ms is not None
    )
    return measured / len(lanes)
