"""Plan generation and selection.

Given the probes the engine has already run plus the user-requested mode, the
planner produces a :class:`PlanCandidate` whose expected completion time is
minimal under the current objective.

This module is intentionally probe-consumer-only: it does not perform any I/O.
The engine calls it after it has resolved the source and gathered probes.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from urllib.parse import urlparse

from ..constants import KIB, MIB
from ..models import DirectProbe, HelperProbe
from ..utils import helper_label

from .models import (
    DeviceContext,
    Direction,
    LaneCapability,
    LaneKind,
    PlanCandidate,
    PlanEstimate,
    TransferIntent,
)
from .objective import ObjectiveConfig, estimate_plan, objective_config_from_environment, selection_score
from .priors import PriorsStore

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


def _reference_direct_for_filter(directs: list[LaneCapability]) -> LaneCapability | None:
    """Pick a throughput reference for relay-vs-direct filtering."""
    if not directs:
        return None
    return max(directs, key=lambda d: d.throughput_mbps or 0.0)


def _is_loopback_endpoint(endpoint: str | None) -> bool:
    """Return True when ``endpoint`` resolves to a loopback host.

    A loopback peer shares the target device's physical network interface,
    so adding it to a hybrid plan does NOT add bandwidth - it just splits
    the existing uplink with the direct lane. Loopback peers are still
    useful for *cached* chunks (disk-speed serve), but not for fresh
    fetches from the source. The planner treats them accordingly.
    """
    if not endpoint:
        return False
    try:
        host = (urlparse(endpoint).hostname or "").lower()
    except ValueError:
        return False
    if host in _LOOPBACK_HOSTS:
        return True
    return host.startswith("127.") or host.startswith("169.254.")

TINY_BYTES = 16 * MIB
MEDIUM_BYTES = 256 * MIB

# Phase 2.3/2.9: relays whose measured throughput is a tiny fraction of
# direct don't meaningfully contribute and risk creating stragglers.
# Phase 2.9 loosened the threshold from 0.20 -> 0.03 because on high-RTT
# routes (Sydney/Tokyo-to-client) a 256 KB probe measures the TCP
# slow-start ramp, not steady state. Actual helper throughput can be
# 10-15x the probe number - Tokyo Fly helper probed at 2.8 Mbps but
# delivered 31.5 Mbps in real chunk transfers to Montreal. The old 20%
# floor silently dropped helpers that would have pulled their weight.
#
# The work-stealing queue and live replanner handle true stragglers
# (lanes that finish zero chunks in the observe window get retired),
# so the filter is now only a safety net against egregiously broken
# helpers (floor of max(3%_of_direct, 1 Mbps)).
SLOW_RELAY_DROP_FACTOR = 0.03
# Priors are post-transfer measurements (ground truth). If they are
# substantially higher than a small TCP-slow-start-dominated probe, they may
# lift the current estimate, discounted slightly for variance. The lift is
# bounded so an old prior from a materially different route cannot swamp a
# fresh bad probe (the asymmetric local-origin demo exposed this failure).
PRIOR_DISCOUNT = 0.8
PRIOR_MAX_LIFT_FACTOR = 12.0
# Small probes on high-RTT paths are lower bounds even after TTFB subtraction:
# the connection often has not left slow-start. Use a capped ramp multiplier
# as an empirical Bayesian correction. These values are intentionally bounded
# and conservative enough that normal low-RTT probes are left unchanged.
DIRECT_RAMP_RTT_FLOOR_MS = 150.0
# Only inflate clearly slow direct probes. The 1 GiB Hetzner runs showed
# mid-speed 4 MiB direct probes can be real endpoint throttling, not TCP
# startup, and multiplying them produces badly optimistic ETAs.
DIRECT_RAMP_MBPS_CEILING = 25.0
DIRECT_RAMP_BASE_MS = 80.0
DIRECT_RAMP_MAX_FACTOR = 8.0
RELAY_RAMP_RTT_FLOOR_MS = 150.0
RELAY_RAMP_MBPS_CEILING = 40.0
RELAY_RAMP_BASE_MS = 20.0
# 256 KiB helper probes can under-read long-haul steady state. Larger probes
# already observe more of TCP slow-start, so shrink that correction by probe
# size. The origin probe is useful, but the helper-to-client relay leg remains
# the bottleneck that decides whether a helper can actually help this device.
RELAY_RAMP_REFERENCE_PROBE_BYTES = 256 * KIB
RELAY_RAMP_SIZE_DECAY_EXPONENT = 0.7
RELAY_RAMP_MIN_FACTOR_FOR_LARGE_PROBES = 3.0
RELAY_RAMP_MAX_FACTOR = 12.0
RELAY_RAMP_MAX_FACTOR_WITHOUT_ORIGIN = 4.0
# Keep ramp correction tied to measured end-to-end relay throughput. Real
# RIKEN/OVH benchmarks showed that letting a strong helper-origin probe lift a
# 2-3 Mbps helper-to-client probe by 10-12x made medium downloads slower than
# plain curl. Four times the relay probe still allows slow-start recovery, while
# forcing weak helper paths to prove themselves through priors or bigger probes.
HELPER_RELAY_MAX_LIFT_FACTOR = 4.0
# Relays need a meaningful aggregate advantage before the planner gives up a
# strong direct lane. Without this guard, weak relay pools can look attractive
# on paper because the estimator cannot know the client's real downlink cap.
# Medium downloads get a stricter bar because a wrong helper choice has little
# time to amortize probe/setup overhead and prior noise.
RELAY_ADVANTAGE_OVER_DIRECT_FACTOR = 1.25
MEDIUM_RELAY_ADVANTAGE_OVER_DIRECT_FACTOR = 1.50
# Helpers-only avoids direct/helper downlink contention, but the amount of
# planner bias that deserves shrinks as the predicted transfer gets longer.
# On GB-scale runs, a fixed 2x allowance can hide several minutes of estimated
# hybrid benefit.
HELPER_ONLY_SWAP_MAX_RATIO = 2.0
HELPER_ONLY_SWAP_MIN_RATIO = 1.15
HELPER_ONLY_SWAP_FULL_BIAS_SECONDS = 30.0
WEAK_RELAY_DIRECT_GAIN_FRACTION = 0.40
WEAK_RELAY_MIN_DIRECT_GAIN_SECONDS = 30.0
WEAK_RELAY_MAX_DIRECT_GAIN_SECONDS = 120.0


@dataclass
class PlannerConfig:
    """Tunables for plan generation and selection."""

    max_hybrid_helpers: int = 8
    min_expected_improvement: float = 0.05  # 5% threshold over direct-only
    objective: ObjectiveConfig | None = None

    @classmethod
    def from_environment(cls) -> "PlannerConfig":
        """Return planner defaults with safe environment overrides."""
        return cls(
            max_hybrid_helpers=_env_int(
                "SLIPSTREAM_PLANNER_MAX_HYBRID_HELPERS", cls.max_hybrid_helpers
            ),
            min_expected_improvement=_env_float(
                "SLIPSTREAM_PLANNER_MIN_IMPROVEMENT", cls.min_expected_improvement
            ),
        )


@dataclass
class PlanningResult:
    """Outcome of a planning call: the chosen plan plus all scored candidates."""

    chosen: PlanEstimate
    candidates: tuple[PlanEstimate, ...]
    horizon: str


def horizon_for(size_bytes: int) -> str:
    """Classify the transfer size into a planning horizon label."""
    if size_bytes <= TINY_BYTES:
        return "tiny"
    if size_bytes <= MEDIUM_BYTES:
        return "medium"
    return "large"


def direct_lane_from_probe(probe: DirectProbe | None) -> LaneCapability | None:
    if not probe or not probe.ok:
        return None
    bind = probe.bind_address
    label = f"direct@{bind}" if bind else "direct"
    tags: tuple[str, ...] = ("direct",)
    if bind:
        tags = ("direct", "multi_wan", f"bind:{bind}")
    return LaneCapability(
        kind=LaneKind.DIRECT,
        label=label,
        endpoint=None,
        throughput_mbps=_direct_effective_mbps(probe),
        rtt_ms=probe.first_byte_ms,
        trust_level="direct",
        tags=tags,
        local_bind=bind,
    )


def helper_lane_from_probe(probe: HelperProbe) -> LaneCapability:
    rtt_ms = probe.fetch_rtt_ms or probe.origin_rtt_ms or probe.health_rtt_ms
    tags: tuple[str, ...] = (probe.region,) if probe.region else ()
    kind = LaneKind.REMOTE_HELPER
    trust_level = "helper"
    label = helper_label(probe.url)
    if probe.cache_hit:
        kind = LaneKind.CACHE
        trust_level = "helper-cache"
        label = f"cache:{label}"
        tags = (*tags, "cache-hit")
    return LaneCapability(
        kind=kind,
        label=label,
        endpoint=probe.url,
        throughput_mbps=_helper_effective_mbps(probe),
        rtt_ms=rtt_ms,
        trust_level=trust_level,
        tags=tags,
        auth_secret=probe.auth_secret,
    )


def peer_lane_from_probe(probe: HelperProbe) -> LaneCapability:
    """Convert a LAN peer HelperProbe (from TwoLegProbe.to_helper_probe()) into a lane."""
    tags = list(probe.region.split()) if probe.region else ["lan-peer"]
    if _is_loopback_endpoint(probe.url):
        tags.append("loopback")
    return LaneCapability(
        kind=LaneKind.LOCAL_PEER,
        label=f"peer:{helper_label(probe.url)}",
        endpoint=probe.url,
        throughput_mbps=probe.probe_mbps or None,
        rtt_ms=probe.fetch_rtt_ms or probe.origin_rtt_ms,
        trust_level="peer",
        tags=tuple(tags),
        auth_secret=probe.auth_secret,
    )


def plan(
    intent: TransferIntent,
    direct_probe: DirectProbe | None,
    helper_probes: list[HelperProbe],
    device: DeviceContext | None = None,
    priors: PriorsStore | None = None,
    config: PlannerConfig | None = None,
    peer_probes: list[HelperProbe] | None = None,
    extra_direct_probes: list[DirectProbe] | None = None,
) -> PlanningResult:
    """Pick the completion-time-minimizing plan for the given probes.

    ``peer_probes`` are HelperProbe objects produced by ``probe_peer(...)``
    via :meth:`TwoLegProbe.to_helper_probe`, so they carry the bottleneck-leg
    throughput already. They are modeled as LOCAL_PEER lanes.

    ``extra_direct_probes`` adds additional direct legs (e.g. multi-WAN socket
    binds); each becomes its own :class:`LaneKind.DIRECT` capability.
    """
    cfg = config or PlannerConfig.from_environment()
    directs: list[LaneCapability] = []
    for p in [direct_probe, *(extra_direct_probes or [])]:
        if p is None:
            continue
        cap = direct_lane_from_probe(p)
        if cap is not None:
            directs.append(cap)
    if intent.mode == "direct" and not directs:
        # The engine deliberately skips direct probing in direct mode to avoid
        # paying pure setup overhead. The planner still needs a direct lane so
        # --mode direct + planner remains executable.
        directs.append(_unknown_direct_lane())

    helpers = [helper_lane_from_probe(p) for p in helper_probes if p.ok]
    peers = [peer_lane_from_probe(p) for p in (peer_probes or []) if p.ok]

    if priors is not None:
        directs = [_apply_prior(d, intent.source_url, priors) for d in directs]
        directs = [d for d in directs if d is not None]
        helpers = [_apply_prior(h, intent.source_url, priors) for h in helpers]
        peers = [_apply_prior(p, intent.source_url, priors) for p in peers]

    # Phase 2.3: drop relays that can't plausibly help. Skip the filter in
    # explicit "helpers" mode - user asked for helpers, honor that.
    ref_direct = _reference_direct_for_filter(directs)
    if intent.mode in {"auto", "hybrid"}:
        helpers = _filter_slow_relays(ref_direct, helpers)
        peers = _filter_slow_relays(ref_direct, peers)

    size = intent.size_hint or 0
    candidates = list(_generate_candidates(intent.mode, size, directs, helpers, peers, cfg))

    obj = objective_config_from_environment(cfg.objective)
    estimates = tuple(
        estimate_plan(
            c,
            size,
            device=device,
            config=obj,
            direction=intent.direction,
            chunk_size=intent.chunk_size,
        )
        for c in candidates
    )
    primary = directs[0] if directs else None
    chosen = _select(estimates, primary, cfg, size)
    return PlanningResult(chosen=chosen, candidates=estimates, horizon=horizon_for(size))


def plan_upload(
    intent: TransferIntent,
    helper_probes: list[HelperProbe],
    direct_probe: DirectProbe | None = None,
    device: DeviceContext | None = None,
    priors: PriorsStore | None = None,
    config: PlannerConfig | None = None,
) -> PlanningResult:
    """Pick a completion-time-minimizing plan for chunked uploads (client → target).

    When available, ``direct_probe`` measures the target receiver's
    non-mutating upload probe endpoint. Without it, the planner falls back to
    persisted priors, an explicit device uplink cap, or conservative unknowns.
    Helpers come from :func:`select_upload_helpers`.
    """
    if intent.direction != Direction.UPLOAD:
        raise ValueError("plan_upload requires TransferIntent.direction == UPLOAD")
    cfg = config or PlannerConfig.from_environment()
    direct = direct_lane_from_probe(direct_probe)
    if direct is None:
        direct = LaneCapability(
            kind=LaneKind.DIRECT,
            label="direct",
            endpoint=None,
            throughput_mbps=device.uplink_cap_mbps if device else None,
            rtt_ms=None,
            trust_level="direct",
            tags=("upload", "direct"),
            local_bind=None,
        )
    else:
        direct = LaneCapability(
            kind=direct.kind,
            label=direct.label,
            endpoint=direct.endpoint,
            throughput_mbps=direct.throughput_mbps,
            rtt_ms=direct.rtt_ms,
            setup_cost_s=direct.setup_cost_s,
            trust_level=direct.trust_level,
            tags=("upload", "direct"),
            local_bind=direct.local_bind,
        )
    helpers = [helper_lane_from_probe(p) for p in helper_probes if p.ok]
    if priors is not None:
        direct = _apply_prior(direct, intent.source_url, priors)
        helpers = [_apply_prior(h, intent.source_url, priors) for h in helpers]

    if intent.mode in {"auto", "hybrid"}:
        helpers = _filter_slow_relays(direct, helpers)

    size = intent.size_hint or 0
    directs_u: list[LaneCapability] = [direct] if direct else []
    candidates = list(_generate_candidates(intent.mode, size, directs_u, helpers, [], cfg))
    obj = objective_config_from_environment(cfg.objective)
    estimates = tuple(
        estimate_plan(
            c,
            size,
            device=device,
            config=obj,
            direction=Direction.UPLOAD,
            chunk_size=intent.chunk_size,
        )
        for c in candidates
    )
    chosen = _select(estimates, direct, cfg, size)
    return PlanningResult(chosen=chosen, candidates=estimates, horizon=horizon_for(size))


def _apply_prior(
    lane: LaneCapability | None, destination_url: str, priors: PriorsStore
) -> LaneCapability | None:
    """Merge ``lane`` probe signals with persisted priors.

    Priors are post-transfer ground truth, but they are route-state history,
    not facts about this transfer. We use them as a bounded upper correction:
    they can lift a pessimistic current probe, but by at most
    ``PRIOR_MAX_LIFT_FACTOR`` over the current measurement. This preserves the
    useful "learn from real transfers" behavior while avoiding stale priors
    dominating a fresh adverse-route probe.
    """
    if lane is None:
        return None
    if lane.kind == LaneKind.DIRECT:
        lane_id = f"direct:{lane.local_bind}" if lane.local_bind else "direct"
    else:
        lane_id = f"helper:{lane.endpoint or lane.label}"
    prior = priors.get(destination_url, lane_id)
    if prior is None:
        return lane

    probe_mbps = lane.throughput_mbps or 0.0
    prior_mbps = (prior.mbps or 0.0) * PRIOR_DISCOUNT if prior.trials >= 1 else 0.0
    if probe_mbps > 0 and prior_mbps > 0:
        prior_mbps = min(prior_mbps, probe_mbps * PRIOR_MAX_LIFT_FACTOR)
    best_mbps = max(probe_mbps, prior_mbps)

    best_rtt = lane.rtt_ms
    if best_rtt is None and prior.rtt_ms:
        best_rtt = prior.rtt_ms

    return LaneCapability(
        kind=lane.kind,
        label=lane.label,
        endpoint=lane.endpoint,
        throughput_mbps=best_mbps or None,
        rtt_ms=best_rtt or None,
        setup_cost_s=lane.setup_cost_s,
        trust_level=lane.trust_level,
        tags=lane.tags,
        auth_secret=lane.auth_secret,
        local_bind=lane.local_bind,
    )


def _unknown_direct_lane() -> LaneCapability:
    return LaneCapability(
        kind=LaneKind.DIRECT,
        label="direct",
        endpoint=None,
        throughput_mbps=None,
        rtt_ms=None,
        trust_level="direct",
        tags=("direct", "unprobed"),
        local_bind=None,
    )


def _direct_effective_mbps(probe: DirectProbe) -> float | None:
    return _slow_start_adjusted_mbps(
        probe.probe_mbps,
        probe.first_byte_ms,
        rtt_floor_ms=DIRECT_RAMP_RTT_FLOOR_MS,
        mbps_ceiling=DIRECT_RAMP_MBPS_CEILING,
        base_ms=DIRECT_RAMP_BASE_MS,
        max_factor=DIRECT_RAMP_MAX_FACTOR,
    )


def _helper_ramp_max_factor(probe: HelperProbe) -> float:
    if probe.probe_bytes <= RELAY_RAMP_REFERENCE_PROBE_BYTES:
        return RELAY_RAMP_MAX_FACTOR
    size_ratio = RELAY_RAMP_REFERENCE_PROBE_BYTES / probe.probe_bytes
    decayed = RELAY_RAMP_MAX_FACTOR * (size_ratio**RELAY_RAMP_SIZE_DECAY_EXPONENT)
    return max(RELAY_RAMP_MIN_FACTOR_FOR_LARGE_PROBES, decayed)


def _helper_effective_mbps(probe: HelperProbe) -> float | None:
    if probe.cache_hit:
        return probe.probe_mbps or probe.origin_probe_mbps or None
    ramp_max_factor = _helper_ramp_max_factor(probe)
    relay_max_factor = (
        ramp_max_factor
        if probe.origin_probe_mbps > 0 and probe.origin_rtt_ms is not None
        else RELAY_RAMP_MAX_FACTOR_WITHOUT_ORIGIN
    )
    relay = _slow_start_adjusted_mbps(
        probe.probe_mbps,
        probe.fetch_rtt_ms,
        rtt_floor_ms=RELAY_RAMP_RTT_FLOOR_MS,
        mbps_ceiling=RELAY_RAMP_MBPS_CEILING,
        base_ms=RELAY_RAMP_BASE_MS,
        max_factor=relay_max_factor,
    )
    origin = _slow_start_adjusted_mbps(
        probe.origin_probe_mbps,
        probe.origin_rtt_ms,
        rtt_floor_ms=RELAY_RAMP_RTT_FLOOR_MS,
        mbps_ceiling=RELAY_RAMP_MBPS_CEILING,
        base_ms=RELAY_RAMP_BASE_MS,
        max_factor=ramp_max_factor,
    )
    if relay is not None and origin is not None:
        effective = max(probe.probe_mbps or 0.0, min(relay, origin))
    else:
        effective = relay or origin or None
    if effective is None:
        return None
    if probe.probe_mbps > 0:
        relay_cap = probe.probe_mbps * HELPER_RELAY_MAX_LIFT_FACTOR
        effective = max(probe.probe_mbps, min(effective, relay_cap))
    return effective


def _slow_start_adjusted_mbps(
    mbps: float,
    rtt_ms: float | None,
    *,
    rtt_floor_ms: float,
    mbps_ceiling: float,
    base_ms: float,
    max_factor: float,
) -> float | None:
    if mbps <= 0:
        return None
    if rtt_ms is None or rtt_ms < rtt_floor_ms or mbps >= mbps_ceiling:
        return mbps
    factor = min(max_factor, 1.0 + (rtt_ms / base_ms))
    return mbps * factor


def _filter_slow_relays(
    direct: LaneCapability | None,
    relays: list[LaneCapability],
    factor: float = SLOW_RELAY_DROP_FACTOR,
) -> list[LaneCapability]:
    """Drop relays whose throughput is too small relative to the baseline.

    A relay significantly slower than the direct path is a net-negative in
    a work-stealing queue: it takes a chunk, becomes a straggler, and
    blocks transfer completion. The reference is direct when present; when
    absent (helpers-only mode), fall back to the fastest relay so the
    comparison is still meaningful.
    """
    if not relays:
        return relays
    if direct is not None and (direct.throughput_mbps or 0) > 0:
        reference = direct.throughput_mbps
    else:
        reference = max((r.throughput_mbps or 0) for r in relays)
    if reference <= 0:
        return relays
    floor = reference * factor
    return [r for r in relays if (r.throughput_mbps or 0) >= floor]


def _generate_candidates(
    mode: str,
    size: int,
    directs: list[LaneCapability],
    helpers: list[LaneCapability],
    peers: list[LaneCapability],
    cfg: PlannerConfig,
):
    """Yield PlanCandidates compatible with the user-requested ``mode``.

    Peers are treated as a first-class lane source: in ``helpers`` mode they
    are pooled with remote helpers; in ``auto``/``hybrid`` they join hybrid
    candidates and can stand alone.

    ``directs`` may contain multiple :class:`LaneKind.DIRECT` capabilities
    (multi-WAN); they are scheduled in parallel like multiple workers.
    """
    relays = [*helpers, *peers]
    direct_tuple = tuple(directs)

    if mode == "direct":
        if directs:
            yield PlanCandidate(
                lanes=direct_tuple,
                rationale="direct mode" + (" (multi-WAN)" if len(directs) > 1 else ""),
            )
        return
    if mode == "helpers":
        if relays:
            yield PlanCandidate(lanes=tuple(relays), rationale="helpers mode: all relays")
            for relay in relays:
                yield PlanCandidate(
                    lanes=(relay,),
                    rationale=f"helpers mode: {relay.label} solo",
                )
        return

    # auto / hybrid: explore direct-only, each relay-solo, and hybrids.
    horizon = horizon_for(size)
    if directs:
        yield PlanCandidate(
            lanes=direct_tuple,
            rationale="direct only" + (" (multi-WAN)" if len(directs) > 1 else ""),
        )

    for relay in relays:
        yield PlanCandidate(lanes=(relay,), rationale=f"{relay.kind.value} solo: {relay.label}")

    if mode in {"auto", "hybrid"} and relays:
        # Phase 2.6: loopback peers share the target's uplink with direct,
        # so including them in a "direct + peer" hybrid only *splits*
        # bandwidth, never adds it. Exclude them from hybrid-with-direct
        # candidates. They remain available as peer-solo candidates for
        # cache-warm transfers.
        max_hybrid_helpers = max(1, cfg.max_hybrid_helpers)
        best_hybrid = _rank_relays_for_hybrid(
            [r for r in relays if "loopback" not in r.tags],
            size,
        )[:max_hybrid_helpers]
        non_loopback_peers = [p for p in peers if "loopback" not in p.tags]
        if non_loopback_peers:
            best_peer = _rank_relays_for_hybrid(non_loopback_peers, size)[0]
            if best_peer not in best_hybrid:
                best_hybrid = [
                    best_peer,
                    *[r for r in best_hybrid if r is not best_peer],
                ][:max_hybrid_helpers]
        if directs and best_hybrid:
            if horizon != "tiny":
                for n in _subset_sizes(len(best_hybrid)):
                    rationale = (
                        "hybrid: direct + top relays"
                        if n == len(best_hybrid)
                        else f"hybrid: direct + top {n} relay{'s' if n != 1 else ''}"
                    )
                    yield PlanCandidate(
                        lanes=(*directs, *best_hybrid[:n]),
                        rationale=rationale,
                    )
        for n in _subset_sizes(len(best_hybrid), include_one=False):
            yield PlanCandidate(
                lanes=tuple(best_hybrid[:n]),
                rationale=f"relays: top {n}",
            )


def _rank_relays_for_hybrid(relays: list[LaneCapability], size: int) -> list[LaneCapability]:
    """Order relays by useful rate while charging startup latency.

    Throughput dominates large transfers; RTT gets more weight for tiny and
    medium transfers where first-byte latency can erase a helper's bandwidth
    advantage. Unknown-rate relays keep their coordinator order.
    """
    if not relays:
        return []
    if all((r.throughput_mbps or 0.0) <= 0.0 for r in relays):
        return relays
    horizon = horizon_for(size)
    latency_scale = (
        120.0 if horizon == "tiny" else (400.0 if horizon == "medium" else 1200.0)
    )

    def score(relay: LaneCapability) -> float:
        mbps = relay.throughput_mbps or 0.0
        rtt = relay.rtt_ms if relay.rtt_ms is not None else 1000.0
        cache_bonus = 2.0 if relay.kind == LaneKind.CACHE else 1.0
        return (mbps * cache_bonus) / (1.0 + (rtt / latency_scale))

    return sorted(relays, key=score, reverse=True)


def _subset_sizes(count: int, *, include_one: bool = True) -> list[int]:
    """Candidate relay subset sizes to evaluate, bounded by planner config."""
    start = 1 if include_one else 2
    if count < start:
        return []
    return list(range(start, count + 1))


def _select(
    estimates: tuple[PlanEstimate, ...],
    direct: LaneCapability | None,
    cfg: PlannerConfig,
    size_bytes: int = 0,
) -> PlanEstimate:
    """Pick the lowest expected time, favoring direct-only on ties.

    A hybrid plan must beat direct-only by ``min_expected_improvement`` to be
    worth the extra coordination cost.

    Phase 2.10: if a helpers-only plan is close enough to the best
    hybrid-with-direct plan's estimate, prefer helpers-only when relays also
    have a real aggregate throughput advantage over direct. The
    steady-state estimator over-counts direct's contribution when it
    shares the client downlink with helpers: direct's TCP slow-start
    competes with the helpers' warm, keep-alive'd connections and direct
    becomes a straggler. Observed on the user's Montreal-Tokyo-Fly
    bench: estimator said hybrid = 20s, reality was 30s, helpers-only
    delivered the same 16s it did without direct in the mix.
    """
    if not estimates:
        empty = PlanCandidate(lanes=(), rationale="no lanes available")
        return PlanEstimate(
            plan=empty,
            expected_seconds=float("inf"),
            robust_seconds=float("inf"),
            confidence=0.0,
        )

    ranked = sorted(estimates, key=_plan_rank_key)
    best = ranked[0]
    if direct is None:
        return best

    direct_only = next(
        (
            e
            for e in estimates
            if e.plan.lanes and all(lane.kind == LaneKind.DIRECT for lane in e.plan.lanes)
        ),
        None,
    )

    # Swap hybrid-with-direct for the BEST helpers-only candidate when they
    # are close in the estimator, to avoid direct-straggle in practice.
    helpers_only = min(
        (
            e
            for e in estimates
            if not any(lane.kind == LaneKind.DIRECT for lane in e.plan.lanes)
            and any(
                lane.kind in (LaneKind.REMOTE_HELPER, LaneKind.LOCAL_PEER, LaneKind.CACHE)
                for lane in e.plan.lanes
            )
        ),
        key=_plan_rank_key,
        default=None,
    )
    if helpers_only is not None and best is not helpers_only:
        best_has_direct = any(lane.kind == LaneKind.DIRECT for lane in best.plan.lanes)
        # Prefer helpers-only over a close hybrid only when the relay pool has
        # enough aggregate proof. This preserves the direct-straggler fix for
        # real helper wins without repeating the weak-relay medium-download
        # failure where helper-origin speed hid a slow helper-to-client leg.
        if (
            best_has_direct
            and selection_score(best) > 5.0
            and selection_score(helpers_only)
            <= selection_score(best) * _helper_only_swap_ratio(selection_score(best))
            and _relay_mbps(helpers_only) >= (
                _direct_mbps(direct_only) * _relay_advantage_factor(size_bytes)
            )
        ):
            best = helpers_only

    if direct_only is None:
        return best

    if (
        best is not direct_only
        and _relay_mbps(best) > 0
        and _relay_mbps(best)
        < _direct_mbps(direct_only) * _relay_advantage_factor(size_bytes)
        and selection_score(direct_only) - selection_score(best)
        < _weak_relay_required_gain_s(selection_score(direct_only))
    ):
        return direct_only

    threshold = selection_score(direct_only) * (1 - cfg.min_expected_improvement)
    if best is direct_only or selection_score(best) <= threshold:
        return best
    return direct_only


def _plan_rank_key(estimate: PlanEstimate) -> tuple[float, float, float, int]:
    """Rank by completion score, then lower startup latency and complexity."""
    return (
        selection_score(estimate),
        float(estimate.breakdown.get("start_s", 0.0)),
        float(estimate.breakdown.get("energy_s", 0.0)),
        len(estimate.plan.lanes),
    )


def _direct_mbps(estimate: PlanEstimate | None) -> float:
    if estimate is None:
        return 0.0
    return sum(
        lane.throughput_mbps or 0.0
        for lane in estimate.plan.lanes
        if lane.kind == LaneKind.DIRECT
    )


def _relay_mbps(estimate: PlanEstimate) -> float:
    return sum(
        lane.throughput_mbps or 0.0
        for lane in estimate.plan.lanes
        if lane.kind in (LaneKind.REMOTE_HELPER, LaneKind.LOCAL_PEER, LaneKind.CACHE)
    )


def _helper_only_swap_ratio(best_score_s: float) -> float:
    """Return the helpers-only allowance over a hybrid score.

    Short downloads get the empirical 2x contention allowance. For longer
    predicted transfers, the allowance decays toward 15% because the cost of
    leaving direct idle becomes material in wall-clock seconds.
    """
    if best_score_s <= 0:
        return HELPER_ONLY_SWAP_MIN_RATIO
    decay = min(1.0, HELPER_ONLY_SWAP_FULL_BIAS_SECONDS / best_score_s)
    return HELPER_ONLY_SWAP_MIN_RATIO + (
        (HELPER_ONLY_SWAP_MAX_RATIO - HELPER_ONLY_SWAP_MIN_RATIO) * decay
    )


def _relay_advantage_factor(size_bytes: int) -> float:
    """Required relay/direct aggregate Mbps ratio for non-large transfers."""
    if horizon_for(size_bytes) == "large":
        return RELAY_ADVANTAGE_OVER_DIRECT_FACTOR
    return MEDIUM_RELAY_ADVANTAGE_OVER_DIRECT_FACTOR


def _weak_relay_required_gain_s(direct_score_s: float) -> float:
    """Extra gain required before weak relays can augment a strong direct lane."""
    if direct_score_s <= 0:
        return WEAK_RELAY_MIN_DIRECT_GAIN_SECONDS
    return min(
        WEAK_RELAY_MAX_DIRECT_GAIN_SECONDS,
        max(
            WEAK_RELAY_MIN_DIRECT_GAIN_SECONDS,
            direct_score_s * WEAK_RELAY_DIRECT_GAIN_FRACTION,
        ),
    )


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        parsed = int(raw)
    except ValueError:
        return default
    return max(1, min(32, parsed))


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        parsed = float(raw)
    except ValueError:
        return default
    if parsed != parsed or parsed < 0:
        return default
    return min(0.5, parsed)
