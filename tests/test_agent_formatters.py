"""Pure-function tests for the agent's display helpers."""

from __future__ import annotations

from slipstream.agent.app import _format_job


def test_running_job_uses_down_arrow() -> None:
    assert _format_job({"status": "running", "output": "/tmp/foo.iso"}) == "↓ foo.iso"


def test_done_job_uses_check() -> None:
    assert _format_job({"status": "done", "output": "/tmp/foo.iso"}) == "✓ foo.iso"


def test_failed_job_uses_cross() -> None:
    assert _format_job({"status": "failed", "output": "/tmp/foo.iso"}) == "✗ foo.iso"


def test_unknown_status_falls_back_to_question_mark() -> None:
    label = _format_job({"status": "weird", "output": "/tmp/foo.iso"})
    assert label.startswith("?") and "weird" in label


def test_falls_back_to_url_when_no_output() -> None:
    label = _format_job({"status": "running", "url": "https://example.com/big.bin"})
    assert label == "↓ big.bin"
