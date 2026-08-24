"""Cross-process transfer lease behavior."""

from __future__ import annotations

from pathlib import Path

import pytest

from slipstream.leases import TransferLease, TransferLeaseError


def test_second_owner_is_rejected_and_release_allows_reuse(tmp_path: Path) -> None:
    state = tmp_path / "out.bin.part"
    first = TransferLease(state)
    second = TransferLease(state)
    first.acquire()
    try:
        with pytest.raises(TransferLeaseError, match="already in use"):
            second.acquire()
    finally:
        first.release()

    second.acquire()
    second.release()


def test_release_is_idempotent(tmp_path: Path) -> None:
    lease = TransferLease(tmp_path / "state")
    lease.acquire()
    lease.release()
    lease.release()


def test_lease_refuses_a_symlink_path(tmp_path: Path) -> None:
    state = tmp_path / "state"
    lease = TransferLease(state)
    victim = tmp_path / "victim"
    victim.write_text("safe")
    try:
        lease.path.symlink_to(victim)
    except OSError:
        pytest.skip("symlinks are unavailable")
    with pytest.raises(TransferLeaseError, match="could not open transfer lease"):
        lease.acquire()
    assert victim.read_text() == "safe"
