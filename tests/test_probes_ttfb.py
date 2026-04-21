"""Phase 2.2: probe Mbps must reflect steady-state, not TCP/TLS setup."""

from __future__ import annotations

from slipstream.probes.direct import _steady_mbps


def test_steady_mbps_without_first_byte_falls_back_to_total() -> None:
    # 1 MB over 1 second = ~8 Mbps.
    assert abs(_steady_mbps(1_000_000, 1.0, None) - 8.0) < 0.01


def test_steady_mbps_subtracts_ttfb() -> None:
    # 1 MB over 1.0s total, 0.9s of which was TTFB -> transfer took 0.1s.
    # 1 MB * 8 / 0.1 = 80 Mbps steady-state (vs 8 Mbps raw).
    assert abs(_steady_mbps(1_000_000, 1.0, first_byte_ms=900.0) - 80.0) < 0.1


def test_steady_mbps_handles_zero_elapsed() -> None:
    assert _steady_mbps(1_000_000, 0.0, first_byte_ms=None) == 0.0


def test_steady_mbps_guards_divide_by_zero_when_ttfb_equals_elapsed() -> None:
    """If all elapsed time was TTFB, clamp transfer_elapsed to 1 ms."""
    result = _steady_mbps(1024, 1.0, first_byte_ms=1000.0)
    # 1024 * 8 / 0.001 = 8_192_000 bps = 8.192 Mbps. Just assert sane & non-zero.
    assert result > 0


def test_steady_mbps_matches_raw_when_ttfb_is_negligible() -> None:
    """TTFB ~ 0 -> steady ≈ raw."""
    raw = _steady_mbps(10_000_000, 1.0, first_byte_ms=None)
    with_ttfb = _steady_mbps(10_000_000, 1.0, first_byte_ms=1.0)
    assert abs(raw - with_ttfb) < 0.5
