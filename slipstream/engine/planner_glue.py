"""Bridge planner objects to engine Lane objects, plus live replan wiring."""

from __future__ import annotations

import asyncio
import os
import platform
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Awaitable, Callable, TypeVar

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
from ..utils import url_origin

_T = TypeVar("_T")


class LaneRetiredError(RuntimeError):
    """An in-flight operation was cancelled because its lane was retired."""


async def await_lane_operation(
    operation: Callable[[], Awaitable[_T]],
    lane: Lane,
    *,
    poll_interval_s: float = 0.1,
) -> _T:
    """Run one lane operation, cancelling it promptly after live retirement."""
    if not lane.active:
        raise LaneRetiredError(f"lane {lane.label} was retired")
    task = asyncio.create_task(operation())
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=poll_interval_s)
            if task in done:
                return task.result()
            if not lane.active:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise LaneRetiredError(f"lane {lane.label} was retired in flight")
    except asyncio.CancelledError:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise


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
                    auth_secret=cap.auth_secret,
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
                    auth_secret=cap.auth_secret,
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
                    auth_secret=cap.auth_secret,
                    probe_mbps=cap.throughput_mbps or 0.0,
                    score=0.0,
                    region=cap.tags[0] if cap.tags else None,
                )
            )
    return lanes


def direct_standby_from_result(result: PlanningResult) -> tuple[list[Lane], tuple[LaneCapability, ...]]:
    """Return standby direct lane(s) when a non-direct plan has direct fallback.

    The engine can keep these workers dormant and only activate them if live
    helper throughput collapses. This is intentionally limited to direct-only
    candidates the planner already scored; helpers mode does not invent a
    direct path the user did not allow.
    """
    if any(lane.kind == LaneKind.DIRECT for lane in result.chosen.plan.lanes):
        return [], ()
    direct = min(
        (
            estimate
            for estimate in result.candidates
            if estimate.plan.lanes
            and all(lane.kind == LaneKind.DIRECT for lane in estimate.plan.lanes)
        ),
        key=selection_score,
        default=None,
    )
    if direct is None:
        return [], ()
    lanes = plan_to_engine_lanes(direct.plan)
    for lane in lanes:
        lane.standby = True
    return lanes, direct.plan.lanes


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
    transfer_id: str,
    retired_labels: tuple[str, ...],
    reason: str,
    activated_labels: tuple[str, ...] = (),
    emitter: TelemetryEmitter | None = None,
) -> None:
    emitter = emitter or get_emitter()
    emitter.emit(
        Event(
            kind=EventKind.PLAN_REPLANNED,
            transfer_id=transfer_id,
            payload={
                "retired": list(retired_labels),
                "activated": list(activated_labels),
                "reason": reason,
            },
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
    config = config or ReplannerConfig()
    if chunk_size_bytes:
        config = replace(config, chunk_size_bytes=chunk_size_bytes)
    replanner = LiveReplanner(config=config)
    capability_for: dict[str, LaneCapability] = {}
    for engine_lane, cap in zip(engine_lanes, plan_lanes):
        if engine_lane.standby:
            continue
        replanner.register(cap)
        capability_for[cap.label] = cap

    emitter = emitter or get_emitter()
    poll_interval = 0.5

    while not stop_event.is_set():
        await asyncio.sleep(poll_interval)
        for engine_lane, cap in zip(engine_lanes, plan_lanes):
            if not engine_lane.active or engine_lane.standby:
                continue
            state = next(
                (s for s in replanner.active_lanes() if s.lane.label == cap.label), None
            )
            if state is not None:
                state.bytes_done = engine_lane.bytes_done
                state.elapsed_s = engine_lane.elapsed_s
                state.chunks_done = engine_lane.chunks_done
                state.errors = engine_lane.errors

        activated = _activate_standby_direct_if_needed(
            engine_lanes, observed_s=replanner.observed_seconds(), config=config
        )
        if activated:
            emit_replan(
                transfer_id,
                (),
                "activated standby direct lane after helper throughput collapse",
                tuple(activated),
                emitter,
            )
            break

        if replanner.should_replan():
            decision = replanner.decide()
            if decision.retired:
                for engine_lane, cap in zip(engine_lanes, plan_lanes):
                    if cap.label in decision.retired:
                        engine_lane.active = False
                activated = _activate_standby_direct_if_needed(
                    engine_lanes, observed_s=replanner.observed_seconds(), config=config
                )
                emit_replan(
                    transfer_id,
                    decision.retired,
                    decision.reason,
                    tuple(activated),
                    emitter,
                )
            break


def _activate_standby_direct_if_needed(
    engine_lanes: list[Lane],
    *,
    observed_s: float,
    config: ReplannerConfig,
) -> list[str]:
    standby_direct = [
        lane
        for lane in engine_lanes
        if lane.kind == "direct" and lane.standby and lane.active
    ]
    if not standby_direct:
        return []

    primary = [lane for lane in engine_lanes if not lane.standby and lane.active]
    if not primary:
        return _activate_lanes(standby_direct)

    if observed_s < config.direct_takeover_observe_seconds:
        return []

    measured_mbps = sum(lane.measured_mbps for lane in primary if lane.bytes_done > 0)
    if measured_mbps <= 0:
        if any(lane.errors > 0 for lane in primary):
            return _activate_lanes(standby_direct)
        return []

    direct_mbps = max((lane.probe_mbps for lane in standby_direct), default=0.0)
    if direct_mbps > 0 and measured_mbps < direct_mbps * config.direct_takeover_factor:
        return _activate_lanes(standby_direct)
    return []


def _activate_lanes(lanes: list[Lane]) -> list[str]:
    labels: list[str] = []
    for lane in lanes:
        lane.standby = False
        lane.active = True
        labels.append(lane.label)
    return labels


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
    coordinator_token = os.environ.get("SLIPSTREAM_COORDINATOR_TOKEN", "").strip()
    headers = (
        {"Authorization": f"Bearer {coordinator_token}"} if coordinator_token else {}
    )
    for lane in lanes:
        if lane.kind != "helper" or not lane.helper_url:
            continue
        mbps = lane.non_cache_mbps if lane.non_cache_mbps > 0 else lane.measured_mbps
        payload = {
            "url": lane.helper_url,
            "success": lane.bytes_done > 0 and lane.errors == 0,
            "destination": url_origin(destination_url),
            "mbps": mbps if mbps > 0 else None,
            "error": f"{lane.errors} lane error(s)" if lane.errors else None,
        }
        try:
            response = await client.post(
                endpoint,
                json=payload,
                headers=headers,
                timeout=5.0,
            )
            response.raise_for_status()
        except httpx.HTTPError:
            continue
