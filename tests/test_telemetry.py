"""Tests for telemetry event scaffolding."""

from __future__ import annotations

import json
from pathlib import Path

from slipstream.telemetry import (
    Event,
    EventKind,
    JSONLEmitter,
    NullEmitter,
    get_emitter,
    set_emitter,
)


class TestEvent:
    def test_to_json_structure(self) -> None:
        e = Event(kind=EventKind.PLAN_SELECTED, transfer_id="t1", payload={"score": 9})
        data = e.to_json()
        assert data["kind"] == "plan.selected"
        assert data["transfer_id"] == "t1"
        assert data["payload"] == {"score": 9}
        assert isinstance(data["timestamp"], float)


class TestEmitters:
    def test_default_emitter_is_null_emitter(self) -> None:
        assert isinstance(get_emitter(), NullEmitter)

    def test_jsonl_emitter_writes_events(self, tmp_path: Path) -> None:
        path = tmp_path / "events.jsonl"
        emitter = JSONLEmitter(path)
        emitter.emit(Event(kind=EventKind.TRANSFER_STARTED, transfer_id="t1"))
        emitter.emit(Event(kind=EventKind.TRANSFER_COMPLETED, transfer_id="t1"))
        emitter.close()

        lines = path.read_text().strip().splitlines()
        assert len(lines) == 2
        first = json.loads(lines[0])
        assert first["kind"] == "transfer.started"
        assert first["transfer_id"] == "t1"

    def test_set_emitter_swap(self, tmp_path: Path) -> None:
        previous = get_emitter()
        try:
            path = tmp_path / "events.jsonl"
            new = JSONLEmitter(path)
            set_emitter(new)
            assert get_emitter() is new
        finally:
            set_emitter(previous)
