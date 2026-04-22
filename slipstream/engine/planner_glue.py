"""Bridge planner objects to engine Lane objects, plus live replan wiring."""

from __future__ import annotations

import asyncio
import os
import platform
import uuid
from dataclasses import replace
from pathlib import Path

import httpx

from ..models import Lane
from ..planner import (
    DeviceContext,
    LaneCapability,
    LaneKind,
    LiveReplanner,
    PlanCandidate,
    PlanningResult,
    PriorsStore,
    ReplannerConfig,
    explain_planning_result,
    selection_score,
)
from ..telemetry import Event, EventKind, TelemetryEmitter, get_emitter


def _cap_from_env(name: str) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def build_device_context() -> DeviceContext:
    """Best-effort device snapshot for the planner.

    Optional caps (Mbps) for steady-state clamping in :func:`estimate_plan`:
    ``SLIPSTREAM_DOWNLINK_CAP_MBPS``, ``SLIPSTREAM_UPLINK_CAP_MBPS``.
    """
    return DeviceContext(
        hostname=platform.node() or "unknown",
        os=platform.system().lower() or "unknown",
        downlink_cap_mbps=_cap_from_env("SLIPSTREAM_DOWNLINK_CAP_MBPS"),
        uplink_cap_mbps=_cap_from_env("SLIPSTREAM_UPLINK_CAP_MBPS"),
    )


def plan_to_engine_lanes(plan: PlanCandidate) -> list[Lane]:
    """Materialize planner lanes as engine lane objects."""
    lanes: list[Lane] = []
    for cap in plan.lanes:
        if cap.kind == LaneKind.DIRECT:
            lanes.append(
                Lane(
                    kind="direct",
                    label=cap.label,
                    probe_mbps=cap.throughput_mbps or 0.0,
                    score=0.0,
                    region=cap.tags[0] if cap.tags else None,
                    local_bind=cap.local_bind,
                )
            )
        elif cap.kind in (LaneKind.REMOTE_HELPER, LaneKind.CACHE):
            lanes.append(
                Lane(
                    kind="helper",
                    label=cap.label,
                    helper_url=cap.endpoint,
                    probe_mbps=cap.throughput_mbps or 0.0,
                    score=0.0,
                    region=cap.tags[0] if cap.tags else None,
                )
            )
        elif cap.kind == LaneKind.LOCAL_PEER:
            lanes.append(
                Lane(
                    kind="peer",
                    label=cap.label,
                    helper_url=cap.endpoint,
                    probe_mbps=cap.throughput_mbps or 0.0,
                    score=0.0,
                    region=cap.tags[0] if cap.tags else None,
                )
            )
    return lanes


def emit_plan_selected(
    transfer_id: str, result: PlanningResult, emitter: TelemetryEmitter | None = None
) -> None:
    """Log the chosen plan plus the top alternatives considered."""
    emitter = emitter or get_emitter()
    top = sorted(result.candidates, key=selection_score)[:5]
    emitter.emit(
        Event(
            kind=EventKind.PLAN_SELECTED,
            transfer_id=transfer_id,
            payload={
                "horizon": result.horizon,
                "explanation": explain_planning_result(result),
                "chosen": {
                    "rationale": result.chosen.plan.rationale,
                    "expected_seconds": result.chosen.expected_seconds,
                    "robust_seconds": result.chosen.robust_seconds,
                    "variance_seconds": result.chosen.variance_seconds,
                    "lanes": [_lane_payload(lane) for lane in result.chosen.plan.lanes],
                    "breakdown": result.chosen.breakdown,
                    "confidence": result.chosen.confidence,
                },
                "candidates": [
                    {
                        "rationale": e.plan.rationale,
                        "expected_seconds": e.expected_seconds,
                        "robust_seconds": e.robust_seconds,
                        "lanes": [_lane_payload(lane) for lane in e.plan.lanes],
                    }
                    for e in top
                ],
            },
        )
    )


def emit_replan(
    transfer_id: str, retired_labels: tuple[str, ...], reason: str,
    emitter: TelemetryEmitter | None = None,
) -> None:
    emitter = emitter or get_emitter()
    emitter.emit(
        Event(
            kind=EventKind.PLAN_REPLANNED,
            transfer_id=transfer_id,
            payload={"retired": list(retired_labels), "reason": reason},
        )
    )


def _lane_payload(lane: LaneCapability) -> dict:
    return {
        "kind": lane.kind.value,
        "label": lane.label,
        "endpoint": lane.endpoint,
        "throughput_mbps": lane.throughput_mbps,
        "rtt_ms": lane.rtt_ms,
        "local_bind": lane.local_bind,
    }


async def live_replan_task(
    transfer_id: str,
    engine_lanes: list[Lane],
    plan_lanes: tuple[LaneCapability, ...],
    stop_event: asyncio.Event,
    config: ReplannerConfig | None = None,
    chunk_size_bytes: int | None = None,
    emitter: TelemetryEmitter | None = None,
) -> None:
    """Watch live engine lanes; retire underperformers; emit telemetry.

    Lanes are matched to planner :class:`LaneCapability` entries by position
    (the engine list is built from the same plan). When a retirement
    decision is made, the corresponding ``engine_lane.active`` is set to
    ``False`` so its worker exits gracefully.
    """
    if chunk_size_bytes:
        config = replace(config or ReplannerConfig(), chunk_size_bytes=chunk_size_bytes)
    replanner = LiveReplanner(config=config)
    capability_for: dict[str, LaneCapability] = {}
    for engine_lane, cap in zip(engine_lanes, plan_lanes):
        replanner.register(cap)
        capability_for[cap.label] = cap

    emitter = emitter or get_emitter()
    poll_interval = 0.5

    while not stop_event.is_set():
        await asyncio.sleep(poll_interval)
        for engine_lane, cap in zip(engine_lanes, plan_lanes):
            if not engine_lane.active:
                continue
            replanner.record_chunk(cap, 0, 0.0)
            state = next(
                (s for s in replanner.active_lanes() if s.lane.label == cap.label), None
            )
            if state is not None:
                state.bytes_done = engine_lane.bytes_done
                state.elapsed_s = engine_lane.elapsed_s
                state.chunks_done = engine_lane.chunks_done
                state.errors = engine_lane.errors

        if replanner.should_replan():
            decision = replanner.decide()
            if decision.retired:
                for engine_lane, cap in zip(engine_lanes, plan_lanes):
                    if cap.label in decision.retired:
                        engine_lane.active = False
                emit_replan(transfer_id, decision.retired, decision.reason, emitter)
            break


def new_transfer_id() -> str:
    return uuid.uuid4().hex[:12]


def update_priors_from_lanes(
    priors: PriorsStore,
    destination_url: str,
    engine_lanes: list[Lane],
    plan_lanes: tuple[LaneCapability, ...],
) -> None:
    """Update persistent priors with actually-measured lane throughput.

    Phase 2.6: uses each lane's ``non_cache_mbps`` so cache hits don't
    inflate a peer's recorded throughput. A lane that served entirely
    from cache (non_cache_mbps == 0) is skipped entirely rather than
    treated as a 0 Mbps lane - we simply have no new honest measurement
    for it this transfer.
    """
    for engine_lane, cap in zip(engine_lanes, plan_lanes):
        if engine_lane.bytes_done <= 0 or engine_lane.elapsed_s <= 0:
            continue
        mbps = engine_lane.non_cache_mbps
        if mbps <= 0:
            continue  # all cache, no honest signal to record
        if engine_lane.kind == "direct":
            lane_id = f"direct:{cap.local_bind}" if cap.local_bind else "direct"
        else:
            lane_id = engine_lane.id
        priors.update(destination_url, lane_id, mbps, cap.rtt_ms)
    priors.save()


def default_priors() -> PriorsStore:
    path = Path(os.environ.get("SLIPSTREAM_PRIORS", "~/.slipstream/priors.json")).expanduser()
    return PriorsStore(path=path)


async def report_helper_outcomes(
    client: httpx.AsyncClient,
    coordinator: str,
    destination_url: str,
    lanes: list[Lane],
) -> None:
    """Best-effort helper outcome reporting for coordinator route history."""
    if not coordinator:
        return
    endpoint = f"{coordinator.rstrip('/')}/helpers/outcomes"
    for lane in lanes:
        if lane.kind != "helper" or not lane.helper_url:
            continue
        mbps = lane.non_cache_mbps if lane.non_cache_mbps > 0 else lane.measured_mbps
        payload = {
            "url": lane.helper_url,
            "success": lane.bytes_done > 0 and lane.errors == 0,
            "destination": destination_url,
            "mbps": mbps if mbps > 0 else None,
            "error": f"{lane.errors} lane error(s)" if lane.errors else None,
        }
        try:
            await client.post(endpoint, json=payload, timeout=5.0)
        except httpx.HTTPError:
            continue
