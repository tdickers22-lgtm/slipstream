"""Tests for the completion-time estimator."""

from __future__ import annotations

import pytest

from slipstream.planner.models import (
    DeviceContext,
    LaneCapability,
    LaneKind,
    PlanCandidate,
)
from slipstream.planner.objective import ObjectiveConfig, estimate_plan


def _direct(mbps: float = 100.0, rtt_ms: float = 20.0) -> LaneCapability:
    return LaneCapability(
        kind=LaneKind.DIRECT, label="direct", throughput_mbps=mbps, rtt_ms=rtt_ms
    )


def _helper(label: str, mbps: float = 200.0, rtt_ms: float = 60.0) -> LaneCapability:
    return LaneCapability(
        kind=LaneKind.REMOTE_HELPER,
        label=label,
        endpoint=f"https://{label}.example.com",
        throughput_mbps=mbps,
        rtt_ms=rtt_ms,
    )


class TestEstimatePlan:
    def test_empty_plan_is_infeasible(self) -> None:
        est = estimate_plan(PlanCandidate(lanes=()), size_bytes=1024)
        assert est.expected_seconds == float("inf")
        assert est.confidence == 0.0

    def test_steady_time_inverse_to_throughput(self) -> None:
        slow = estimate_plan(PlanCandidate(lanes=(_direct(50, 20),)), 100 * 1024 * 1024)
        fast = estimate_plan(PlanCandidate(lanes=(_direct(500, 20),)), 100 * 1024 * 1024)
        assert fast.expected_seconds < slow.expected_seconds

    def test_startup_dominated_for_tiny_files(self) -> None:
        est = estimate_plan(PlanCandidate(lanes=(_direct(1000, 200),)), 1024)
        assert est.breakdown["start_s"] > est.breakdown["steady_s"]

    def test_parallel_helpers_faster_than_one(self) -> None:
        one = estimate_plan(
            PlanCandidate(lanes=(_helper("h1", 100),)),
            size_bytes=512 * 1024 * 1024,
        )
        many = estimate_plan(
            PlanCandidate(lanes=(_helper("h1", 100), _helper("h2", 100), _helper("h3", 100))),
            size_bytes=512 * 1024 * 1024,
        )
        assert many.expected_seconds < one.expected_seconds

    def test_device_cap_clamps_combined_throughput(self) -> None:
        device = DeviceContext(hostname="h", os="macos", downlink_cap_mbps=100.0)
        plan = PlanCandidate(
            lanes=(_helper("h1", 500), _helper("h2", 500), _helper("h3", 500))
        )
        capped = estimate_plan(plan, size_bytes=1024 * 1024 * 1024, device=device)
        uncapped = estimate_plan(plan, size_bytes=1024 * 1024 * 1024)
        assert capped.expected_seconds > uncapped.expected_seconds

    def test_confidence_reflects_measurements(self) -> None:
        measured = estimate_plan(
            PlanCandidate(lanes=(_direct(100, 20), _helper("h1", 100, 60))),
            size_bytes=100 * 1024 * 1024,
        )
        unmeasured = estimate_plan(
            PlanCandidate(lanes=(LaneCapability(kind=LaneKind.DIRECT, label="x"),)),
            size_bytes=100 * 1024 * 1024,
        )
        assert measured.confidence == pytest.approx(1.0)
        assert unmeasured.confidence == 0.0

    def test_worst_rtt_determines_startup(self) -> None:
        cfg = ObjectiveConfig(unknown_rtt_ms=0.0, unknown_mbps=100.0, finalize_seconds=0.0)
        fast = _helper("fast", 100, rtt_ms=10)
        slow = _helper("slow", 100, rtt_ms=500)
        est = estimate_plan(PlanCandidate(lanes=(fast, slow)), size_bytes=1024, config=cfg)
        assert est.breakdown["start_s"] == pytest.approx(0.5)
