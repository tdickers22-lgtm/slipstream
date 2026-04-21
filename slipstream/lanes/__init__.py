"""Logical lane types for the Slipstream v2 blueprint.

Execution and HTTP workers live in :mod:`slipstream.engine`. The planner models
(:class:`~slipstream.planner.models.LaneCapability`, :class:`~slipstream.planner.models.LaneKind`)
describe what each lane contributes; this package exists so imports match the
architecture document (direct / remote helper / local peer).

For the concrete in-process ``Lane`` struct used by the chunk queue, see
:class:`slipstream.models.Lane`.
"""

from ..models import Lane
from ..planner.models import LaneCapability, LaneKind

__all__ = ["Lane", "LaneCapability", "LaneKind"]
