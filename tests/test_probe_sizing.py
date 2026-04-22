"""Download probe sizing heuristics."""

from __future__ import annotations

from slipstream.constants import KIB, MIB
from slipstream.engine.download import (
    _direct_probe_bytes_for_size,
    _force_helper_probe_for_size,
    _helper_probe_bytes_for_size,
)


def test_small_download_keeps_requested_direct_probe() -> None:
    assert _direct_probe_bytes_for_size(32 * MIB, 256 * KIB) == 256 * KIB


def test_large_download_uses_one_mib_direct_probe_floor() -> None:
    assert _direct_probe_bytes_for_size(300 * MIB, 256 * KIB) == 1 * MIB


def test_huge_download_uses_four_mib_direct_probe_floor() -> None:
    assert _direct_probe_bytes_for_size(2 * 1024 * MIB, 256 * KIB) == 4 * MIB


def test_user_requested_larger_probe_wins() -> None:
    assert _direct_probe_bytes_for_size(2 * 1024 * MIB, 8 * MIB) == 8 * MIB


def test_large_download_uses_smaller_helper_probe_floor() -> None:
    assert _helper_probe_bytes_for_size(700 * MIB, 256 * KIB) == 512 * KIB


def test_huge_download_uses_one_mib_helper_probe_floor() -> None:
    assert _helper_probe_bytes_for_size(2 * 1024 * MIB, 256 * KIB) == 1 * MIB


def test_user_requested_larger_helper_probe_wins() -> None:
    assert _helper_probe_bytes_for_size(2 * 1024 * MIB, 2 * MIB) == 2 * MIB


def test_auto_mode_still_forces_helper_probe() -> None:
    assert _force_helper_probe_for_size("auto", 32 * MIB, False)


def test_large_explicit_relay_modes_force_helper_probe() -> None:
    assert _force_helper_probe_for_size("helpers", 2 * 1024 * MIB, False)
    assert _force_helper_probe_for_size("hybrid", 2 * 1024 * MIB, False)


def test_small_explicit_helpers_can_still_skip_destination_probe() -> None:
    assert not _force_helper_probe_for_size("helpers", 32 * MIB, False)
