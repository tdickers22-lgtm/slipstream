"""Cross-process advisory leases for transfer state files."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import BinaryIO


class TransferLeaseError(RuntimeError):
    """Another process already owns the same transfer state."""


class TransferLease:
    """A non-blocking OS-backed lock that is released even after a crash."""

    def __init__(self, state_path: Path):
        self.path = state_path.with_name(f".{state_path.name}.slipstream.lock")
        self._file: BinaryIO | None = None

    def acquire(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self.path, flags, 0o600)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(f"lease path is not a regular file: {self.path}")
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            handle = os.fdopen(fd, "a+b")
        except OSError as exc:
            if "fd" in locals():
                try:
                    os.close(fd)
                except OSError:
                    pass
            raise TransferLeaseError(
                f"could not open transfer lease {self.path}: {exc}"
            ) from exc
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, BlockingIOError) as exc:
            handle.close()
            raise TransferLeaseError(f"transfer state is already in use: {self.path}") from exc
        handle.seek(0)
        handle.truncate()
        handle.write(f"pid={os.getpid()}\n".encode())
        handle.flush()
        self._file = handle

    def release(self) -> None:
        handle = self._file
        if handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()
            self._file = None

    def __enter__(self) -> TransferLease:
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.release()
