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

from .models import DeviceContext, LaneCapability, PlanCandidate, PlanEstimate

DEFAULT_FINALIZE_SECONDS = 0.1
DEFAULT_UNKNOWN_MBPS = 5.0
DEFAULT_UNKNOWN_RTT_MS = 500.0
PARALLELISM_EFFICIENCY = 0.9  # real-world lane stacking never gets 100% sum.


@dataclass
class ObjectiveConfig:
    """Tunables controlling the completion-time objective."""

    finalize_seconds: float = DEFAULT_FINALIZE_SECONDS
    unknown_mbps: float = DEFAULT_UNKNOWN_MBPS
    unknown_rtt_ms: float = DEFAULT_UNKNOWN_RTT_MS
    parallelism_efficiency: float = PARALLELISM_EFFICIENCY


def estimate_plan(
    plan: PlanCandidate,
    size_bytes: int,
    device: DeviceContext | None = None,
    config: ObjectiveConfig | None = None,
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
    t_steady = _steady_seconds(plan.lanes, size_bytes, device, cfg)
    t_final = cfg.finalize_seconds

    expected = t_start + t_steady + t_final
    confidence = _confidence(plan.lanes)
    return PlanEstimate(
        plan=plan,
        expected_seconds=expected,
        confidence=confidence,
        breakdown={
            "start_s": t_start,
            "steady_s": t_steady,
            "finalize_s": t_final,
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
) -> float:
    """Sum lane throughputs with diminishing returns and device cap."""
    mbps_sum = sum(
        (lane.throughput_mbps if lane.throughput_mbps is not None else cfg.unknown_mbps)
        for lane in lanes
    )
    effective = mbps_sum * cfg.parallelism_efficiency
    if device and device.downlink_cap_mbps:
        effective = min(effective, device.downlink_cap_mbps)
    if effective <= 0:
        return float("inf")
    bits = size_bytes * 8
    return bits / (effective * 1e6)


def _confidence(lanes: tuple[LaneCapability, ...]) -> float:
    """Rough confidence: fraction of lanes with both measured RTT + throughput."""
    if not lanes:
        return 0.0
    measured = sum(
        1 for lane in lanes if lane.throughput_mbps is not None and lane.rtt_ms is not None
    )
    return measured / len(lanes)
