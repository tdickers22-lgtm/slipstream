"""Plan generation and selection.

Given the probes the engine has already run plus the user-requested mode, the
planner produces a :class:`PlanCandidate` whose expected completion time is
minimal under the current objective.

This module is intentionally probe-consumer-only: it does not perform any I/O.
The engine calls it after it has resolved the source and gathered probes.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..constants import MIB
from ..models import DirectProbe, HelperProbe
from ..utils import helper_label
from .models import (
    DeviceContext,
    LaneCapability,
    LaneKind,
    PlanCandidate,
    PlanEstimate,
    TransferIntent,
)
from .objective import ObjectiveConfig, estimate_plan
from .priors import PriorsStore

TINY_BYTES = 16 * MIB
MEDIUM_BYTES = 256 * MIB


@dataclass
class PlannerConfig:
    """Tunables for plan generation and selection."""

    max_hybrid_helpers: int = 4
    min_expected_improvement: float = 0.05  # 5% threshold over direct-only
    objective: ObjectiveConfig | None = None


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
    return LaneCapability(
        kind=LaneKind.DIRECT,
        label="direct",
        endpoint=None,
        throughput_mbps=probe.probe_mbps or None,
        rtt_ms=probe.first_byte_ms,
        trust_level="direct",
        tags=("direct",),
    )


def helper_lane_from_probe(probe: HelperProbe) -> LaneCapability:
    rtt_ms = probe.fetch_rtt_ms or probe.origin_rtt_ms or probe.health_rtt_ms
    return LaneCapability(
        kind=LaneKind.REMOTE_HELPER,
        label=helper_label(probe.url),
        endpoint=probe.url,
        throughput_mbps=probe.probe_mbps or probe.origin_probe_mbps or None,
        rtt_ms=rtt_ms,
        trust_level="helper",
        tags=(probe.region,) if probe.region else (),
    )


def peer_lane_from_probe(probe: HelperProbe) -> LaneCapability:
    """Convert a LAN peer HelperProbe (from TwoLegProbe.to_helper_probe()) into a lane."""
    return LaneCapability(
        kind=LaneKind.LOCAL_PEER,
        label=f"peer:{helper_label(probe.url)}",
        endpoint=probe.url,
        throughput_mbps=probe.probe_mbps or None,
        rtt_ms=probe.fetch_rtt_ms or probe.origin_rtt_ms,
        trust_level="peer",
        tags=(probe.region,) if probe.region else ("lan-peer",),
    )


def plan(
    intent: TransferIntent,
    direct_probe: DirectProbe | None,
    helper_probes: list[HelperProbe],
    device: DeviceContext | None = None,
    priors: PriorsStore | None = None,
    config: PlannerConfig | None = None,
    peer_probes: list[HelperProbe] | None = None,
) -> PlanningResult:
    """Pick the completion-time-minimizing plan for the given probes.

    ``peer_probes`` are HelperProbe objects produced by ``probe_peer(...)``
    via :meth:`TwoLegProbe.to_helper_probe`, so they carry the bottleneck-leg
    throughput already. They are modeled as LOCAL_PEER lanes.
    """
    cfg = config or PlannerConfig()
    direct = direct_lane_from_probe(direct_probe)
    helpers = [helper_lane_from_probe(p) for p in helper_probes if p.ok]
    peers = [peer_lane_from_probe(p) for p in (peer_probes or []) if p.ok]

    if priors is not None:
        direct = _apply_prior(direct, intent.source_url, priors)
        helpers = [_apply_prior(h, intent.source_url, priors) for h in helpers]
        peers = [_apply_prior(p, intent.source_url, priors) for p in peers]

    size = intent.size_hint or 0
    candidates = list(_generate_candidates(intent.mode, size, direct, helpers, peers, cfg))

    estimates = tuple(
        estimate_plan(c, size, device=device, config=cfg.objective) for c in candidates
    )
    chosen = _select(estimates, direct, cfg)
    return PlanningResult(chosen=chosen, candidates=estimates, horizon=horizon_for(size))


def _apply_prior(
    lane: LaneCapability | None, destination_url: str, priors: PriorsStore
) -> LaneCapability | None:
    """Fill gaps in ``lane`` using a persisted prior, if present."""
    if lane is None:
        return None
    if lane.throughput_mbps and lane.rtt_ms:
        return lane
    lane_id = "direct" if lane.kind == LaneKind.DIRECT else f"helper:{lane.endpoint or lane.label}"
    prior = priors.get(destination_url, lane_id)
    if prior is None:
        return lane
    return LaneCapability(
        kind=lane.kind,
        label=lane.label,
        endpoint=lane.endpoint,
        throughput_mbps=lane.throughput_mbps or (prior.mbps or None),
        rtt_ms=lane.rtt_ms if lane.rtt_ms is not None else (prior.rtt_ms or None),
        setup_cost_s=lane.setup_cost_s,
        trust_level=lane.trust_level,
        tags=lane.tags,
    )


def _generate_candidates(
    mode: str,
    size: int,
    direct: LaneCapability | None,
    helpers: list[LaneCapability],
    peers: list[LaneCapability],
    cfg: PlannerConfig,
):
    """Yield PlanCandidates compatible with the user-requested ``mode``.

    Peers are treated as a first-class lane source: in ``helpers`` mode they
    are pooled with remote helpers; in ``auto``/``hybrid`` they join hybrid
    candidates and can stand alone.
    """
    relays = [*helpers, *peers]

    if mode == "direct":
        if direct:
            yield PlanCandidate(lanes=(direct,), rationale="direct mode")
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
    if direct:
        yield PlanCandidate(lanes=(direct,), rationale="direct only")

    for relay in relays:
        yield PlanCandidate(lanes=(relay,), rationale=f"{relay.kind.value} solo: {relay.label}")

    if mode in {"auto", "hybrid"} and relays:
        best = sorted(relays, key=lambda r: r.throughput_mbps or 0.0, reverse=True)[
            : cfg.max_hybrid_helpers
        ]
        if peers:
            best_peer = max(peers, key=lambda p: p.throughput_mbps or 0.0)
            if best_peer not in best:
                best = [best_peer, *[r for r in best if r is not best_peer]][
                    : cfg.max_hybrid_helpers
                ]
        if direct:
            if horizon != "tiny":
                yield PlanCandidate(
                    lanes=(direct, *best),
                    rationale="hybrid: direct + top relays",
                )
            if horizon == "large" and len(best) >= 2:
                yield PlanCandidate(
                    lanes=(direct, *best[:2]),
                    rationale="hybrid: direct + top 2 relays",
                )
        yield PlanCandidate(
            lanes=tuple(best),
            rationale=f"relays: top {len(best)}",
        )


def _select(
    estimates: tuple[PlanEstimate, ...],
    direct: LaneCapability | None,
    cfg: PlannerConfig,
) -> PlanEstimate:
    """Pick the lowest expected time, favoring direct-only on ties.

    A hybrid plan must beat direct-only by ``min_expected_improvement`` to be
    worth the extra coordination cost.
    """
    if not estimates:
        empty = PlanCandidate(lanes=(), rationale="no lanes available")
        return PlanEstimate(plan=empty, expected_seconds=float("inf"), confidence=0.0)

    ranked = sorted(estimates, key=lambda e: e.expected_seconds)
    best = ranked[0]
    if direct is None:
        return best

    direct_only = next(
        (e for e in estimates if len(e.plan.lanes) == 1 and e.plan.lanes[0].kind == LaneKind.DIRECT),
        None,
    )
    if direct_only is None:
        return best

    threshold = direct_only.expected_seconds * (1 - cfg.min_expected_improvement)
    if best is direct_only or best.expected_seconds <= threshold:
        return best
    return direct_only
