"""Tests for human-readable planner explanations."""

from __future__ import annotations

from slipstream.models import DirectProbe, HelperProbe
from slipstream.planner import TransferIntent
from slipstream.planner.core import plan
from slipstream.planner.explanation import explain_planning_result
from slipstream.planner.models import Direction


def test_explain_planning_result_coherent() -> None:
    direct = DirectProbe(ok=True, probe_mbps=50.0, first_byte_ms=30.0, score=50.0)
    helpers = [
        HelperProbe(
            url="https://h1.example",
            ok=True,
            probe_mbps=80.0,
            fetch_rtt_ms=40.0,
        )
    ]
    intent = TransferIntent(
        direction=Direction.DOWNLOAD,
        source_url="https://origin.example/f.bin",
        target="/tmp/f.bin",
        size_hint=50 * 1024 * 1024,
        mode="auto",
    )
    result = plan(intent, direct, helpers)
    text = explain_planning_result(result)
    assert "transfer:" in text
    assert result.horizon in text
    assert "direct" in text.lower() or "relay" in text.lower() or "solo" in text.lower()
