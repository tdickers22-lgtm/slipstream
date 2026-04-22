"""Tests for the completion-time estimator."""

from __future__ import annotations

import pytest

from slipstream.planner.models import (
    DeviceContext,
    Direction,
    LaneCapability,
    LaneKind,
    PlanCandidate,
)
from slipstream.planner.objective import (
    ObjectiveConfig,
    estimate_plan,
    objective_config_from_environment,
)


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

    def test_large_multilane_eta_accounts_for_chunk_schedule(self) -> None:
        cfg = ObjectiveConfig(
            unknown_rtt_ms=0.0,
            unknown_mbps=100.0,
            finalize_seconds=0.0,
            parallelism_efficiency=1.0,
            energy_penalty_s=0.0,
        )
        size = 1024 * 1024 * 1024
        plan = PlanCandidate(
            lanes=(
                _helper("yyz", 60.0, 120.0),
                _helper("nrt", 44.0, 1200.0),
                _helper("syd", 42.0, 1050.0),
            )
        )

        est = estimate_plan(plan, size_bytes=size, config=cfg)
        aggregate = (size * 8) / ((60.0 + 44.0 + 42.0) * 1e6)

        assert est.breakdown["steady_model"] == 1.0
        assert est.breakdown["chunk_count"] >= 12.0
        assert est.breakdown["steady_s"] > aggregate

    def test_calibration_file_adjusts_lane_rate_factors(self, tmp_path, monkeypatch) -> None:
        calibration = tmp_path / "calibration.json"
        calibration.write_text(
            """
            {
              "objective": {
                "rate_factors": {"direct": 0.5},
                "parallelism_efficiency": 1.0,
                "lane_rate_cv": 0.25
              }
            }
            """
        )
        monkeypatch.setenv("SLIPSTREAM_PLANNER_CALIBRATION", str(calibration))
        size = 100 * 1024 * 1024

        calibrated = estimate_plan(
            PlanCandidate(lanes=(_direct(100, 0),)),
            size_bytes=size,
            config=objective_config_from_environment(),
        )
        baseline = estimate_plan(
            PlanCandidate(lanes=(_direct(100, 0),)),
            size_bytes=size,
            config=ObjectiveConfig(parallelism_efficiency=1.0),
        )

        assert calibrated.breakdown["steady_s"] == pytest.approx(
            baseline.breakdown["steady_s"] * 2
        )
        assert calibrated.breakdown["variance_s2"] > baseline.breakdown["variance_s2"]

    def test_device_cap_clamps_combined_throughput(self) -> None:
        device = DeviceContext(hostname="h", os="macos", downlink_cap_mbps=100.0)
        plan = PlanCandidate(
            lanes=(_helper("h1", 500), _helper("h2", 500), _helper("h3", 500))
        )
        capped = estimate_plan(plan, size_bytes=1024 * 1024 * 1024, device=device)
        uncapped = estimate_plan(plan, size_bytes=1024 * 1024 * 1024)
        assert capped.expected_seconds > uncapped.expected_seconds

    def test_uplink_cap_used_for_upload_direction(self) -> None:
        device = DeviceContext(
            hostname="h", os="macos", uplink_cap_mbps=50.0, downlink_cap_mbps=1_000_000.0
        )
        plan = PlanCandidate(lanes=(_helper("h1", 500), _helper("h2", 500)))
        capped = estimate_plan(
            plan,
            size_bytes=1024 * 1024 * 1024,
            device=device,
            direction=Direction.UPLOAD,
        )
        down = estimate_plan(
            plan,
            size_bytes=1024 * 1024 * 1024,
            device=device,
            direction=Direction.DOWNLOAD,
        )
        assert capped.expected_seconds > down.expected_seconds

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

    def test_direct_penalty_applies_only_in_mixed_plans(self) -> None:
        cfg = ObjectiveConfig(
            unknown_rtt_ms=0.0,
            unknown_mbps=100.0,
            finalize_seconds=0.0,
            parallelism_efficiency=1.0,
            direct_contention_penalty=0.5,
        )
        size = 100 * 1024 * 1024

        direct_solo = estimate_plan(PlanCandidate(lanes=(_direct(100, 0),)), size_bytes=size, config=cfg)
        mixed = estimate_plan(
            PlanCandidate(lanes=(_direct(100, 0), _helper("h1", 100, 0))),
            size_bytes=size,
            config=cfg,
        )

        # Solo direct lane should not be penalized.
        assert direct_solo.breakdown["steady_s"] == pytest.approx((size * 8) / (100 * 1e6))
        # In mixed plans, only direct gets discounted: 100 * 0.5 + 100 = 150 Mbps.
        assert mixed.breakdown["steady_s"] == pytest.approx((size * 8) / (150 * 1e6))

    def test_energy_penalty_per_extra_relay(self) -> None:
        cfg = ObjectiveConfig(
            unknown_rtt_ms=0.0,
            unknown_mbps=100.0,
            finalize_seconds=0.0,
            parallelism_efficiency=1.0,
            energy_penalty_s=0.05,
        )
        size = 10 * 1024 * 1024
        one = estimate_plan(
            PlanCandidate(lanes=(_helper("h1", 100, 0),)),
            size_bytes=size,
            config=cfg,
        )
        three = estimate_plan(
            PlanCandidate(
                lanes=(_helper("h1", 100, 0), _helper("h2", 100, 0), _helper("h3", 100, 0))
            ),
            size_bytes=size,
            config=cfg,
        )
        assert one.breakdown["energy_s"] == pytest.approx(0.0)
        assert three.breakdown["energy_s"] == pytest.approx(0.10)
        cfg_no_e = ObjectiveConfig(
            unknown_rtt_ms=0.0,
            unknown_mbps=100.0,
            finalize_seconds=0.0,
            parallelism_efficiency=1.0,
            energy_penalty_s=0.0,
        )
        three_without = estimate_plan(
            PlanCandidate(
                lanes=(_helper("h1", 100, 0), _helper("h2", 100, 0), _helper("h3", 100, 0))
            ),
            size_bytes=size,
            config=cfg_no_e,
        )
        assert three.expected_seconds == pytest.approx(three_without.expected_seconds + 0.10)

    def test_risk_lambda_inflates_robust_score(self) -> None:
        plan = PlanCandidate(lanes=(_helper("h1", 50, 60), _helper("h2", 50, 60)))
        size = 200 * 1024 * 1024
        mean = estimate_plan(plan, size_bytes=size)
        risky = estimate_plan(
            plan,
            size_bytes=size,
            config=ObjectiveConfig(risk_lambda=1.0, unknown_rtt_ms=50.0, unknown_mbps=100.0),
        )
        assert risky.robust_seconds is not None
        assert risky.robust_seconds >= mean.expected_seconds
        assert risky.variance_seconds > 0.0
