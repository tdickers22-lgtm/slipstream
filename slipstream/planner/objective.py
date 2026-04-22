"""Completion-time objective function and helpers.

The planner picks the plan with the lowest **robust** completion score (unless
``risk_lambda`` is 0, in which case it reduces to mean time).

**Model (blueprint § objective function)**

Let total time decompose as:

    T ≈ T_start + T_steady + T_finalize + T_energy

* ``T_start`` — parallel lane startup; bounded by the slowest lane's first-byte
  RTT (fork-join style: all lanes must be warm before steady parallel pull).
* ``T_steady`` — transfer phase: ``S · 8 / (η · R_eff)`` with ``R_eff`` the
  effective aggregate Mbps (sum of lane rates after contention + efficiency).
* ``T_finalize`` — hash, rename, manifest close (constant).
* ``T_energy`` — small sidenote penalty for extra relays beyond the first.

**Risk (probe noise)**

Probed Mbps are noisy (TCP slow-start, short probes). We approximate
``Var(T_steady)`` with a coefficient-of-variation model: uncertainty shrinks
with more parallel lanes (diversification) and with higher **confidence**
(fraction of lanes with both RTT and throughput measured).

**Robust score**

    T_robust = E[T] + λ · √(Var(T))

with ``λ = risk_lambda`` (env ``SLIPSTREAM_PLANNER_RISK_LAMBDA``, default 0).
When λ=0, ranking uses mean time only.

Throughput is modeled in **megabits per second**. RTT is in **milliseconds**.
Size is in **bytes**. All time outputs are in **seconds**.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, replace

from ..chunking import choose_chunk_size
from ..constants import MIB
from .calibration import load_calibration_from_environment
from .models import DeviceContext, Direction, LaneCapability, LaneKind, PlanCandidate, PlanEstimate

DEFAULT_FINALIZE_SECONDS = 0.1
DEFAULT_UNKNOWN_MBPS = 5.0
DEFAULT_UNKNOWN_RTT_MS = 500.0
PARALLELISM_EFFICIENCY = 0.9  # real-world lane stacking never gets 100% sum.
DIRECT_CONTENTION_PENALTY = 0.5
# Blueprint sidenote: small penalty for each *additional* remote/peer relay
# beyond the first, so the planner does not add relays for negligible gain.
DEFAULT_ENERGY_PENALTY_S = 0.03
# How much probe throughput noise inflates Var(T_steady) at baseline confidence.
DEFAULT_LANE_RATE_CV = 0.12
SCHEDULED_STEADY_THRESHOLD_BYTES = 512 * MIB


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
    # λ in T_robust = E[T] + λ·√Var(T). 0 = rank by mean only.
    risk_lambda: float = 0.0
    lane_rate_cv: float = DEFAULT_LANE_RATE_CV
    direct_rate_factor: float = 1.0
    remote_helper_rate_factor: float = 1.0
    local_peer_rate_factor: float = 1.0
    cache_rate_factor: float = 1.0


def objective_config_from_environment(base: ObjectiveConfig | None = None) -> ObjectiveConfig:
    """Merge ``base`` with planner objective environment overrides."""
    cfg = base or ObjectiveConfig()
    raw = os.environ.get("SLIPSTREAM_PLANNER_RISK_LAMBDA", "").strip()
    if raw:
        try:
            cfg = replace(cfg, risk_lambda=float(raw))
        except ValueError:
            pass
    calibration = load_calibration_from_environment()
    if calibration is not None:
        cfg = replace(
            cfg,
            parallelism_efficiency=(
                calibration.parallelism_efficiency
                if calibration.parallelism_efficiency is not None
                else cfg.parallelism_efficiency
            ),
            direct_contention_penalty=(
                calibration.direct_contention_penalty
                if calibration.direct_contention_penalty is not None
                else cfg.direct_contention_penalty
            ),
            lane_rate_cv=(
                calibration.lane_rate_cv
                if calibration.lane_rate_cv is not None
                else cfg.lane_rate_cv
            ),
            direct_rate_factor=calibration.factor_for_kind("direct"),
            remote_helper_rate_factor=calibration.factor_for_kind("remote_helper"),
            local_peer_rate_factor=calibration.factor_for_kind("local_peer"),
            cache_rate_factor=calibration.factor_for_kind("cache"),
        )
    return cfg


def estimate_plan(
    plan: PlanCandidate,
    size_bytes: int,
    device: DeviceContext | None = None,
    config: ObjectiveConfig | None = None,
    direction: Direction = Direction.DOWNLOAD,
    chunk_size: int | None = None,
) -> PlanEstimate:
    """Return a :class:`PlanEstimate` for ``plan`` assuming ``size_bytes``."""
    cfg = config or ObjectiveConfig()
    if not plan.lanes:
        return PlanEstimate(
            plan=plan,
            expected_seconds=float("inf"),
            robust_seconds=float("inf"),
            confidence=0.0,
            breakdown={"reason": 0.0},
        )

    t_start = _startup_seconds(plan.lanes, cfg)
    t_steady, steady_breakdown = _steady_seconds(
        plan.lanes,
        size_bytes,
        device,
        cfg,
        direction=direction,
        chunk_size=chunk_size,
    )
    t_final = cfg.finalize_seconds
    t_energy = _energy_seconds(plan.lanes, cfg)

    expected = t_start + t_steady + t_final + t_energy
    confidence = _confidence(plan.lanes)
    var_total = _completion_variance(
        t_start, t_steady, plan.lanes, confidence, cfg
    )
    robust = expected + cfg.risk_lambda * math.sqrt(max(0.0, var_total))

    return PlanEstimate(
        plan=plan,
        expected_seconds=expected,
        variance_seconds=var_total,
        robust_seconds=robust,
        confidence=confidence,
        breakdown={
            "start_s": t_start,
            "steady_s": t_steady,
            "finalize_s": t_final,
            "energy_s": t_energy,
            "variance_s2": var_total,
            "risk_lambda": cfg.risk_lambda,
            **steady_breakdown,
        },
    )


def _completion_variance(
    t_start: float,
    t_steady: float,
    lanes: tuple[LaneCapability, ...],
    confidence: float,
    cfg: ObjectiveConfig,
) -> float:
    """Approximate Var(T) for independent-ish phase noise (probe CV model).

    * Startup variance is small relative to RTT jitter (fraction of t_start).
    * Steady variance scales as (t_steady · cv_eff)² with cv_eff decreasing in
      √n lanes and increasing when confidence is low (unknown μ, RTT).
    """
    n = max(len(lanes), 1)
    # Diversification: more parallel lanes → lower relative rate uncertainty.
    cv_lane = cfg.lane_rate_cv / math.sqrt(n)
    # Epistemic: poorly measured plans get a wider band.
    cv_epistemic = 0.22 * (1.0 - confidence)
    cv_eff = cv_lane + cv_epistemic
    var_steady = (t_steady * cv_eff) ** 2 if t_steady < float("inf") else 0.0
    var_start = (0.07 * t_start) ** 2
    # Energy/finalize treated as near-deterministic here.
    return max(0.0, var_steady + var_start)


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
    chunk_size: int | None = None,
) -> tuple[float, dict[str, float]]:
    """Estimate steady transfer time after lane startup.

    For large multi-lane transfers, simulate the same chunked work-stealing
    shape the engine will use. The aggregate bandwidth formula is optimistic
    when there are only a handful of large chunks: the slowest assigned chunk
    can dominate completion even when summed Mbps looks strong.
    """
    rates = _effective_lane_rates_mbps(lanes, device, cfg, direction)
    effective = sum(rates)
    if effective <= 0:
        return float("inf"), {"steady_model": 0.0}

    if size_bytes >= SCHEDULED_STEADY_THRESHOLD_BYTES and len(rates) > 1:
        fastest = max(rates, default=0.0)
        actual_chunk_size = choose_chunk_size(
            size_bytes, len(rates), chunk_size, fastest
        )
        scheduled = _scheduled_chunk_seconds(rates, size_bytes, actual_chunk_size)
        return scheduled, {
            "steady_model": 1.0,
            "chunk_size_bytes": float(actual_chunk_size),
            "chunk_count": float(math.ceil(size_bytes / actual_chunk_size)),
            "aggregate_steady_s": (size_bytes * 8) / (effective * 1e6),
        }

    bits = size_bytes * 8
    return bits / (effective * 1e6), {"steady_model": 0.0}


def _effective_lane_rates_mbps(
    lanes: tuple[LaneCapability, ...],
    device: DeviceContext | None,
    cfg: ObjectiveConfig,
    direction: Direction,
) -> list[float]:
    has_direct = any(lane.kind == LaneKind.DIRECT for lane in lanes)
    is_mixed_plan = has_direct and len(lanes) > 1
    rates: list[float] = []
    for lane in lanes:
        lane_mbps = lane.throughput_mbps if lane.throughput_mbps is not None else cfg.unknown_mbps
        lane_mbps *= _rate_factor_for_kind(lane.kind, cfg)
        if is_mixed_plan and lane.kind == LaneKind.DIRECT:
            lane_mbps *= cfg.direct_contention_penalty
        rates.append(max(0.0, lane_mbps * cfg.parallelism_efficiency))
    if device:
        cap: float | None = None
        if direction == Direction.DOWNLOAD and device.downlink_cap_mbps:
            cap = device.downlink_cap_mbps
        elif direction == Direction.UPLOAD and device.uplink_cap_mbps:
            cap = device.uplink_cap_mbps
        if cap is not None:
            total = sum(rates)
            if total > cap and total > 0:
                scale = cap / total
                rates = [rate * scale for rate in rates]
    return rates


def _rate_factor_for_kind(kind: LaneKind, cfg: ObjectiveConfig) -> float:
    if kind == LaneKind.DIRECT:
        return cfg.direct_rate_factor
    if kind == LaneKind.REMOTE_HELPER:
        return cfg.remote_helper_rate_factor
    if kind == LaneKind.LOCAL_PEER:
        return cfg.local_peer_rate_factor
    if kind == LaneKind.CACHE:
        return cfg.cache_rate_factor
    return 1.0


def _scheduled_chunk_seconds(
    rates_mbps: list[float],
    size_bytes: int,
    chunk_size: int,
) -> float:
    """Greedy list-scheduling ETA for identical lane workers and range chunks."""
    if not rates_mbps or chunk_size <= 0:
        return float("inf")
    availability = [0.0 for _ in rates_mbps]
    remaining = size_bytes
    while remaining > 0:
        next_lane = min(range(len(availability)), key=availability.__getitem__)
        this_chunk = min(chunk_size, remaining)
        rate = rates_mbps[next_lane]
        if rate <= 0:
            return float("inf")
        availability[next_lane] += (this_chunk * 8) / (rate * 1e6)
        remaining -= this_chunk
    return max(availability, default=0.0)


def _energy_seconds(lanes: tuple[LaneCapability, ...], cfg: ObjectiveConfig) -> float:
    """Extra relays beyond the first incur a small planning-time penalty."""
    relay_count = sum(
        1
        for lane in lanes
        if lane.kind in (LaneKind.REMOTE_HELPER, LaneKind.LOCAL_PEER, LaneKind.CACHE)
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


def selection_score(estimate: PlanEstimate) -> float:
    """Scalar used to rank plans (robust completion time)."""
    if estimate.robust_seconds is not None:
        return estimate.robust_seconds
    return estimate.expected_seconds
