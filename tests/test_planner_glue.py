"""Tests for the planner<->engine glue layer."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from slipstream.engine.planner_glue import (
    LaneRetiredError,
    _activate_standby_direct_if_needed,
    await_lane_operation,
    build_device_context,
    direct_standby_from_result,
    plan_to_engine_lanes,
    report_helper_outcomes,
    update_priors_from_lanes,
)
from slipstream.models import Lane
from slipstream.planner.models import (
    DeviceContext,
    LaneCapability,
    LaneKind,
    PlanCandidate,
    PlanEstimate,
)
from slipstream.planner.core import PlanningResult
from slipstream.planner.replanner import ReplannerConfig
from slipstream.planner.priors import PriorsStore


def test_plan_to_engine_lanes_preserves_kind_and_endpoint() -> None:
    plan = PlanCandidate(
        lanes=(
            LaneCapability(kind=LaneKind.DIRECT, label="direct", throughput_mbps=100),
            LaneCapability(
                kind=LaneKind.REMOTE_HELPER,
                label="h1",
                endpoint="https://h1.example",
                throughput_mbps=200,
                auth_secret="helper-secret",
            ),
        )
    )
    lanes = plan_to_engine_lanes(plan)
    assert [lane.kind for lane in lanes] == ["direct", "helper"]
    assert lanes[1].helper_url == "https://h1.example"
    assert lanes[1].probe_mbps == 200
    assert lanes[1].auth_secret == "helper-secret"


def test_build_device_context_populates_basic_fields() -> None:
    ctx = build_device_context()
    assert isinstance(ctx, DeviceContext)
    assert ctx.hostname
    assert ctx.os


def test_lane_retirement_cancels_inflight_operation_promptly() -> None:
    cancelled = False

    async def go() -> None:
        lane = Lane(kind="helper", label="slow", helper_url="https://slow.example")

        async def operation() -> None:
            nonlocal cancelled
            try:
                await asyncio.Event().wait()
            finally:
                cancelled = True

        task = asyncio.create_task(
            await_lane_operation(operation, lane, poll_interval_s=0.001)
        )
        await asyncio.sleep(0.01)
        lane.active = False
        with pytest.raises(LaneRetiredError, match="retired in flight"):
            await task

    asyncio.run(go())
    assert cancelled


def test_direct_standby_from_result_arms_direct_fallback() -> None:
    direct = LaneCapability(kind=LaneKind.DIRECT, label="direct", throughput_mbps=80)
    helper = LaneCapability(
        kind=LaneKind.REMOTE_HELPER,
        label="h1",
        endpoint="https://h1.example",
        throughput_mbps=120,
    )
    result = PlanningResult(
        chosen=PlanEstimate(
            plan=PlanCandidate(lanes=(helper,), rationale="helper"),
            expected_seconds=10,
        ),
        candidates=(
            PlanEstimate(plan=PlanCandidate(lanes=(helper,)), expected_seconds=10),
            PlanEstimate(plan=PlanCandidate(lanes=(direct,)), expected_seconds=12),
        ),
        horizon="large",
    )

    lanes, caps = direct_standby_from_result(result)

    assert [lane.label for lane in lanes] == ["direct"]
    assert lanes[0].standby
    assert caps == (direct,)


def test_standby_direct_activates_when_helpers_underperform() -> None:
    helper = Lane(
        kind="helper",
        label="h1",
        helper_url="https://h1.example",
        bytes_done=10_000_000,
        elapsed_s=10.0,
    )
    direct = Lane(kind="direct", label="direct", probe_mbps=80.0, standby=True)

    activated = _activate_standby_direct_if_needed(
        [helper, direct],
        observed_s=20.0,
        config=ReplannerConfig(direct_takeover_observe_seconds=8.0),
    )

    assert activated == ["direct"]
    assert not direct.standby


def test_update_priors_from_lanes_writes_measurements(tmp_path: Path) -> None:
    priors = PriorsStore(path=tmp_path / "priors.json")
    plan_lanes = (
        LaneCapability(kind=LaneKind.DIRECT, label="direct", throughput_mbps=100),
        LaneCapability(
            kind=LaneKind.REMOTE_HELPER, label="h1", endpoint="https://h1.example",
            throughput_mbps=200, rtt_ms=30,
        ),
    )
    engine_lanes = [
        Lane(kind="direct", label="direct", bytes_done=100_000_000, elapsed_s=1.0),
        Lane(kind="helper", label="h1", helper_url="https://h1.example",
             bytes_done=200_000_000, elapsed_s=1.0),
    ]
    update_priors_from_lanes(priors, "https://origin.example/file", engine_lanes, plan_lanes)

    direct_prior = priors.get("https://origin.example/file", "direct")
    helper_prior = priors.get("https://origin.example/file", "helper:https://h1.example")
    assert direct_prior is not None and direct_prior.mbps > 0
    assert helper_prior is not None and helper_prior.mbps > 0


def test_report_helper_outcomes_posts_remote_helper_only(monkeypatch) -> None:
    seen: list[tuple[dict, str | None]] = []
    monkeypatch.setenv("SLIPSTREAM_COORDINATOR_TOKEN", "control-token")

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append((json_payload(request), request.headers.get("authorization")))
        return httpx.Response(200, request=request, json={"ok": True})

    async def go() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="http://coord") as client:
            await report_helper_outcomes(
                client,
                "http://coord",
                "https://origin.example/file",
                [
                    Lane(kind="direct", label="direct", bytes_done=10, elapsed_s=1),
                    Lane(
                        kind="helper",
                        label="h1",
                        helper_url="https://h1.example",
                        bytes_done=100_000_000,
                        elapsed_s=2.0,
                    ),
                ],
            )

    asyncio.run(go())

    assert len(seen) == 1
    payload, authorization = seen[0]
    assert payload["url"] == "https://h1.example"
    assert payload["success"] is True
    assert payload["destination"] == "https://origin.example"
    assert payload["mbps"] > 0
    assert authorization == "Bearer control-token"


def json_payload(request: httpx.Request) -> dict:
    import json

    return json.loads(request.content.decode("utf-8"))
