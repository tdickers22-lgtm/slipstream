"""Phase 2.1: auto-mode skip-helpers-discovery heuristic."""

from __future__ import annotations

from slipstream.constants import MIB, SKIP_HELPERS_DIRECT_MBPS_FLOOR, SKIP_HELPERS_FILE_SIZE_CEILING
from slipstream.engine.download import _auto_skip_helpers_reason
from slipstream.models import DirectProbe


def _probe(mbps: float, ok: bool = True) -> DirectProbe:
    return DirectProbe(ok=ok, probe_mbps=mbps, first_byte_ms=50.0, score=mbps)


def test_skip_small_file_fast_direct() -> None:
    reason = _auto_skip_helpers_reason(
        "auto", size=27 * MIB, direct_probe=_probe(80)
    )
    assert reason, "should skip helpers for a fast-direct medium file"


def test_dont_skip_large_file() -> None:
    reason = _auto_skip_helpers_reason(
        "auto", size=SKIP_HELPERS_FILE_SIZE_CEILING + 1, direct_probe=_probe(200)
    )
    assert not reason


def test_dont_skip_slow_direct() -> None:
    reason = _auto_skip_helpers_reason(
        "auto", size=27 * MIB,
        direct_probe=_probe(SKIP_HELPERS_DIRECT_MBPS_FLOOR - 1),
    )
    assert not reason


def test_dont_skip_hybrid_mode() -> None:
    """User explicitly asked for hybrid; don't override their request."""
    reason = _auto_skip_helpers_reason(
        "hybrid", size=27 * MIB, direct_probe=_probe(200)
    )
    assert not reason


def test_dont_skip_helpers_mode() -> None:
    reason = _auto_skip_helpers_reason(
        "helpers", size=27 * MIB, direct_probe=_probe(200)
    )
    assert not reason


def test_dont_skip_without_direct_probe() -> None:
    reason = _auto_skip_helpers_reason("auto", size=27 * MIB, direct_probe=None)
    assert not reason


def test_dont_skip_when_direct_probe_failed() -> None:
    reason = _auto_skip_helpers_reason(
        "auto", size=27 * MIB, direct_probe=_probe(0, ok=False)
    )
    assert not reason
