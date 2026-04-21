"""Structured telemetry emission for transfer planning and execution.

Phase 0 ships the event schema and a default no-op emitter. Later phases wire
these events into the planner and lane workers so plan decisions, replans,
retries, and per-lane outcomes can be logged and replayed.
"""

from .events import (
    Event,
    EventKind,
    JSONLEmitter,
    NullEmitter,
    TelemetryEmitter,
    get_emitter,
    set_emitter,
)

__all__ = [
    "Event",
    "EventKind",
    "JSONLEmitter",
    "NullEmitter",
    "TelemetryEmitter",
    "get_emitter",
    "set_emitter",
]
