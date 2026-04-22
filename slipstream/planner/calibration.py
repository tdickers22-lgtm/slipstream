"""Load planner calibration generated from real transfer telemetry.

The planner starts from conservative built-in constants. A long-download
benchmark can produce a calibration JSON file with robust actual-vs-planned
ratios. This module keeps that file format small and optional: bad or missing
calibration data never prevents a transfer.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


DEFAULT_CALIBRATION_PATH = Path(
    os.environ.get("SLIPSTREAM_PLANNER_CALIBRATION", "~/.slipstream/planner-calibration.json")
).expanduser()
MIN_RATE_FACTOR = 0.25
MAX_RATE_FACTOR = 4.0
MIN_PARALLELISM_EFFICIENCY = 0.5
MAX_PARALLELISM_EFFICIENCY = 1.15
MIN_DIRECT_CONTENTION = 0.1
MAX_DIRECT_CONTENTION = 1.0
MIN_LANE_RATE_CV = 0.03
MAX_LANE_RATE_CV = 0.8


@dataclass(frozen=True)
class PlannerCalibration:
    """Objective-function overrides learned from real benchmark telemetry."""

    rate_factors: dict[str, float] = field(default_factory=dict)
    parallelism_efficiency: float | None = None
    direct_contention_penalty: float | None = None
    lane_rate_cv: float | None = None

    def factor_for_kind(self, kind: str) -> float:
        """Return the calibrated throughput multiplier for a lane kind."""
        return self.rate_factors.get(kind, 1.0)


def load_calibration_from_environment() -> PlannerCalibration | None:
    """Load planner calibration from env or the default user path."""
    raw = os.environ.get("SLIPSTREAM_PLANNER_CALIBRATION", "").strip()
    path = Path(raw).expanduser() if raw else DEFAULT_CALIBRATION_PATH
    if not path.exists():
        return None
    return load_calibration(path)


def load_calibration(path: Path) -> PlannerCalibration | None:
    """Best-effort parse of a planner calibration JSON file."""
    try:
        data = json.loads(path.expanduser().read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return calibration_from_mapping(data)


def calibration_from_mapping(data: dict[str, Any]) -> PlannerCalibration | None:
    """Convert JSON-like calibration data into a validated object."""
    objective = data.get("objective")
    if not isinstance(objective, dict):
        objective = data

    raw_factors = objective.get("rate_factors", {})
    factors: dict[str, float] = {}
    if isinstance(raw_factors, dict):
        for key, value in raw_factors.items():
            factor = _optional_float(value)
            if factor is not None:
                factors[str(key)] = _clamp(factor, MIN_RATE_FACTOR, MAX_RATE_FACTOR)

    parallelism = _optional_float(objective.get("parallelism_efficiency"))
    contention = _optional_float(objective.get("direct_contention_penalty"))
    cv = _optional_float(objective.get("lane_rate_cv"))

    calibration = PlannerCalibration(
        rate_factors=factors,
        parallelism_efficiency=(
            _clamp(parallelism, MIN_PARALLELISM_EFFICIENCY, MAX_PARALLELISM_EFFICIENCY)
            if parallelism is not None
            else None
        ),
        direct_contention_penalty=(
            _clamp(contention, MIN_DIRECT_CONTENTION, MAX_DIRECT_CONTENTION)
            if contention is not None
            else None
        ),
        lane_rate_cv=(
            _clamp(cv, MIN_LANE_RATE_CV, MAX_LANE_RATE_CV)
            if cv is not None
            else None
        ),
    )
    if (
        not calibration.rate_factors
        and calibration.parallelism_efficiency is None
        and calibration.direct_contention_penalty is None
        and calibration.lane_rate_cv is None
    ):
        return None
    return calibration


def _optional_float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if result != result or result in (float("inf"), float("-inf")):
        return None
    return result


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))
