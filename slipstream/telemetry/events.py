"""Structured transfer events and a swappable emitter.

Event schema is intentionally small and stable so it survives the v2 planner
rollout. Anything more specific (per-lane metrics, planner decisions) travels
inside ``payload``.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from threading import Lock
from typing import Any

from ..utils import open_private_text, redact_url


class EventKind(str, Enum):
    """Canonical transfer-event kinds emitted by v2 components."""

    TRANSFER_STARTED = "transfer.started"
    PLAN_SELECTED = "plan.selected"
    PLAN_REPLANNED = "plan.replanned"
    LANE_STARTED = "lane.started"
    LANE_CHUNK_DONE = "lane.chunk_done"
    LANE_CHUNK_FAILED = "lane.chunk_failed"
    LANE_RETIRED = "lane.retired"
    CACHE_HIT = "cache.hit"
    TRANSFER_COMPLETED = "transfer.completed"
    TRANSFER_FAILED = "transfer.failed"


@dataclass
class Event:
    """A single telemetry event."""

    kind: EventKind
    timestamp: float = field(default_factory=time.time)
    transfer_id: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "timestamp": self.timestamp,
            "transfer_id": self.transfer_id,
            "payload": _sanitize_payload(self.payload),
        }


def _sanitize_payload(value: Any, key: str = "") -> Any:
    """Prevent signed URLs and header secrets from entering telemetry files."""
    lowered = key.lower()
    if "header" in lowered or lowered in {"secret", "token", "authorization"}:
        return "<redacted>"
    if isinstance(value, dict):
        return {str(k): _sanitize_payload(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_payload(item, key) for item in value]
    if isinstance(value, str):
        if "url" in lowered or lowered in {"destination", "source", "target"}:
            return redact_url(value)
    return value


class TelemetryEmitter:
    """Base emitter interface. Default implementation discards events."""

    def emit(self, event: Event) -> None:  # noqa: ARG002
        return None

    def close(self) -> None:
        return None


class NullEmitter(TelemetryEmitter):
    """Default silent emitter."""


class JSONLEmitter(TelemetryEmitter):
    """Append events as JSON Lines to ``path``. Safe across threads."""

    def __init__(self, path: str | os.PathLike[str]):
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = Lock()
        self._fh = open_private_text(self._path, "a")

    def emit(self, event: Event) -> None:
        line = json.dumps(event.to_json(), separators=(",", ":"))
        with self._lock:
            self._fh.write(line)
            self._fh.write("\n")
            self._fh.flush()

    def close(self) -> None:
        with self._lock:
            if not self._fh.closed:
                self._fh.close()


_active: TelemetryEmitter = NullEmitter()


def get_emitter() -> TelemetryEmitter:
    """Return the process-wide emitter."""
    return _active


def set_emitter(emitter: TelemetryEmitter) -> None:
    """Replace the process-wide emitter (closes the previous one)."""
    global _active
    try:
        _active.close()
    except Exception:  # noqa: BLE001
        pass
    _active = emitter
