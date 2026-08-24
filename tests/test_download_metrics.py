"""Download completion metric helpers."""

from __future__ import annotations

from slipstream.engine.download import _downlink_cap_line, _effective_transfer_mbps


def test_effective_transfer_mbps_uses_bytes_and_wall_time() -> None:
    assert _effective_transfer_mbps(125_000_000, 10.0) == 100.0


def test_effective_transfer_mbps_handles_empty_or_zero_time() -> None:
    assert _effective_transfer_mbps(0, 10.0) == 0.0
    assert _effective_transfer_mbps(125_000_000, 0.0) == 0.0


def test_downlink_cap_line_reports_utilization() -> None:
    line = _downlink_cap_line(85.0, 100.0)

    assert "85%" in line
    assert "100 Mbps" in line


def test_downlink_cap_line_omits_without_cap() -> None:
    assert _downlink_cap_line(85.0, None) == ""
