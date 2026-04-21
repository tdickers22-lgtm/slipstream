"""Slipstream v2 planner: completion-time-aware plan selection.

Public surface:

* :class:`TransferIntent`, :class:`DeviceContext`, :class:`LaneCapability`,
  :class:`PlanCandidate`, :class:`PlanEstimate`, :class:`LivePlanState`
  - planning vocabulary used across phases.
* :func:`plan` - pick a completion-time-minimizing plan given probes.
* :func:`estimate_plan` - score one plan.
* :class:`PriorsStore` - persist/recall prior lane metrics per destination.
* :class:`LiveReplanner` - retire bad lanes mid-transfer.
"""

from .core import (
    PlannerConfig,
    PlanningResult,
    direct_lane_from_probe,
    helper_lane_from_probe,
    horizon_for,
    peer_lane_from_probe,
    plan,
    plan_upload,
)
from .models import (
    DeviceContext,
    Direction,
    LaneCapability,
    LaneKind,
    LivePlanState,
    PlanCandidate,
    PlanEstimate,
    TransferIntent,
)
from .explanation import explain_planning_result
from .objective import ObjectiveConfig, estimate_plan, objective_config_from_environment, selection_score
from .priors import PriorMetrics, PriorsStore
from .replanner import LaneLive, LiveReplanner, ReplanDecision, ReplannerConfig

__all__ = [
    "DeviceContext",
    "Direction",
    "LaneCapability",
    "LaneKind",
    "LaneLive",
    "LivePlanState",
    "LiveReplanner",
    "ObjectiveConfig",
    "objective_config_from_environment",
    "selection_score",
    "PlanCandidate",
    "PlanEstimate",
    "PlannerConfig",
    "PlanningResult",
    "PriorMetrics",
    "PriorsStore",
    "ReplanDecision",
    "ReplannerConfig",
    "TransferIntent",
    "direct_lane_from_probe",
    "estimate_plan",
    "explain_planning_result",
    "helper_lane_from_probe",
    "horizon_for",
    "peer_lane_from_probe",
    "plan",
    "plan_upload",
]
