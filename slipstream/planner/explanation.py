"""Plain-language summaries for planner outputs (blueprint §7 definition of done)."""

from __future__ import annotations

from .core import PlanningResult


def explain_planning_result(result: PlanningResult) -> str:
    """Return a short, user-facing sentence about the chosen plan."""
    chosen = result.chosen
    parts: list[str] = []
    for lane in chosen.plan.lanes:
        mbps = lane.throughput_mbps
        mbps_s = f"{mbps:.1f} Mbps" if mbps is not None else "unknown Mbps"
        label = lane.label
        parts.append(f"{label} ({mbps_s})")

    lane_txt = ", ".join(parts) if parts else "(no lanes)"
    rationale = chosen.plan.rationale
    est = chosen.expected_seconds
    if est == float("inf"):
        est_s = "infeasible"
    else:
        est_s = f"~{est:.1f}s wall-clock"

    return (
        f"{result.horizon} transfer: {rationale}. "
        f"Lanes: {lane_txt}. Estimated completion {est_s} "
        f"(confidence {chosen.confidence:.0%})."
    )
