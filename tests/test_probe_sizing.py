"""Download probe sizing heuristics."""

from __future__ import annotations

from slipstream.constants import KIB, MIB
from slipstream.engine.download import _direct_probe_bytes_for_size


def test_small_download_keeps_requested_direct_probe() -> None:
    assert _direct_probe_bytes_for_size(32 * MIB, 256 * KIB) == 256 * KIB


def test_large_download_uses_one_mib_direct_probe_floor() -> None:
    assert _direct_probe_bytes_for_size(300 * MIB, 256 * KIB) == 1 * MIB


def test_huge_download_uses_four_mib_direct_probe_floor() -> None:
    assert _direct_probe_bytes_for_size(2 * 1024 * MIB, 256 * KIB) == 4 * MIB


def test_user_requested_larger_probe_wins() -> None:
    assert _direct_probe_bytes_for_size(2 * 1024 * MIB, 8 * MIB) == 8 * MIB
