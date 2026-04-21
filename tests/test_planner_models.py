"""Smoke tests for planner dataclass construction."""

from __future__ import annotations

import pytest

from slipstream.planner import (
    DeviceContext,
    LaneCapability,
    LivePlanState,
    PlanCandidate,
    PlanEstimate,
    TransferIntent,
)
from slipstream.planner.models import Direction, LaneKind


class TestPlannerModels:
    def test_transfer_intent_defaults(self) -> None:
        intent = TransferIntent(
            direction=Direction.DOWNLOAD,
            source_url="https://example.com/a",
            target="/tmp/a",
        )
        assert intent.mode == "auto"
        assert intent.max_helpers == 0
        assert intent.size_hint is None
        assert intent.metadata == {}

    def test_plan_candidate_carries_lanes(self) -> None:
        direct = LaneCapability(kind=LaneKind.DIRECT, label="direct")
        remote = LaneCapability(kind=LaneKind.REMOTE_HELPER, label="h1", endpoint="https://h1")
        plan = PlanCandidate(lanes=(direct, remote), rationale="auto")
        assert len(plan.lanes) == 2
        assert plan.lanes[1].kind == LaneKind.REMOTE_HELPER

    def test_plan_estimate_holds_breakdown(self) -> None:
        plan = PlanCandidate(lanes=(LaneCapability(kind=LaneKind.DIRECT, label="direct"),))
        est = PlanEstimate(plan=plan, expected_seconds=42.0, breakdown={"setup": 1.0, "transfer": 41.0})
        assert est.breakdown["transfer"] == pytest.approx(41.0)

    def test_live_plan_state_defaults(self) -> None:
        plan = PlanCandidate(lanes=(LaneCapability(kind=LaneKind.DIRECT, label="direct"),))
        state = LivePlanState(plan=plan, started_at=0.0)
        assert state.bytes_done == 0
        assert state.replans == 0
        assert state.per_lane_bytes == {}

    def test_device_context_optional_fields(self) -> None:
        ctx = DeviceContext(hostname="laptop", os="darwin")
        assert ctx.downlink_cap_mbps is None
        assert ctx.lan_reachable_peers == 0
