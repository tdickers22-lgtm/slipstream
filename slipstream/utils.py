"""Small pure helpers shared across CLI, engine, and manifest code."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, TextIO
from urllib.parse import unquote, urlparse, urlsplit, urlunsplit

from .constants import KIB, MIB
from .errors import DownloadError

_PWRITE = getattr(os, "pwrite", None)


def safe_filename(url: str) -> str:
    """Derive a safe output filename from a URL.

    Strips NUL, leading dots, and any path traversal components. Falls back to
    ``"download"`` when the URL's path does not yield a usable name.
    """
    raw_name = Path(urlparse(url).path).name
    name = unquote(raw_name).strip().lstrip(".")
    if not name or "/" in name or "\\" in name:
        return "download"
    name = "".join(
        "_" if ord(char) < 0x20 or ord(char) == 0x7F or char in '<>:"|?*' else char
        for char in name
    ).rstrip(" .")
    if not name or name.partition(".")[0].upper() in {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }:
        return "download"
    while len(name.encode("utf-8")) > 240:
        name = name[:-1]
    if not name:
        return "download"
    return name


def helper_label(url: str) -> str:
    """Short human label for a helper URL (host[:port] when available)."""
    parsed = urlparse(url)
    if not parsed.hostname:
        return url
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    try:
        return f"{host}:{parsed.port}" if parsed.port is not None else host
    except ValueError:
        return host


def redact_url(url: str) -> str:
    """Remove credentials, query parameters, and fragments from a URL."""
    try:
        parts = urlsplit(url)
        hostname = parts.hostname
        if not parts.scheme or not hostname:
            return "<redacted-url>"
        host = f"[{hostname}]" if ":" in hostname else hostname
        try:
            port = parts.port
        except ValueError:
            port = None
        netloc = f"{host}:{port}" if port is not None else host
        return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    except (TypeError, ValueError):
        return "<redacted-url>"


def url_origin(url: str) -> str:
    """Return only the public origin needed for route-level planning."""
    clean = redact_url(url)
    try:
        parts = urlsplit(clean)
        return urlunsplit((parts.scheme, parts.netloc, "", "", ""))
    except (TypeError, ValueError):
        return "<redacted-url>"


_SIZE_UNITS: dict[str, int] = {
    "b": 1,
    "k": KIB,
    "kb": KIB,
    "kib": KIB,
    "m": MIB,
    "mb": MIB,
    "mib": MIB,
    "g": 1024 * MIB,
    "gb": 1024 * MIB,
    "gib": 1024 * MIB,
}


def parse_size(value: str) -> int:
    """Parse a human byte-size like ``"32m"``, ``"1.5gib"`` into bytes."""
    text = value.strip().lower()
    if not text:
        raise argparse.ArgumentTypeError("size cannot be empty")

    multiplier = 1
    number = text
    for suffix, mul in sorted(_SIZE_UNITS.items(), key=lambda it: len(it[0]), reverse=True):
        if text.endswith(suffix):
            number = text[: -len(suffix)]
            multiplier = mul
            break

    try:
        size = float(number)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"invalid size: {value!r}") from e
    if size <= 0:
        raise argparse.ArgumentTypeError("size must be positive")
    return max(1, int(size * multiplier))


def utc_now() -> str:
    """Current UTC timestamp as an ISO 8601 string."""
    return datetime.now(timezone.utc).isoformat()


def atomic_write_json(path: Path, data: object) -> None:
    """Write owner-only JSON atomically without following predictable symlinks."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    tmp = Path(raw_tmp)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        handle = os.fdopen(fd, "w", encoding="utf-8")
        fd = -1
        with handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        try:
            path.chmod(0o600)
        except OSError:
            pass
        _fsync_directory(path.parent)
    except Exception:
        if fd >= 0:
            os.close(fd)
        tmp.unlink(missing_ok=True)
        raise


def atomic_write_text(path: Path, content: str, *, mode: int = 0o600) -> None:
    """Atomically replace a UTF-8 text file without following its old path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    tmp = Path(raw_tmp)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        handle = os.fdopen(fd, "w", encoding="utf-8")
        fd = -1
        with handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        try:
            path.chmod(mode)
        except OSError:
            pass
        _fsync_directory(path.parent)
    except Exception:
        if fd >= 0:
            os.close(fd)
        tmp.unlink(missing_ok=True)
        raise


def _fsync_directory(path: Path) -> None:
    """Best-effort durability for a preceding rename on supporting systems."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def open_private_text(path: Path, mode: str) -> TextIO:
    """Open a UTF-8 text file with owner-only permissions.

    This intentionally supports only the simple read/append/write modes used
    by local state, credential, telemetry, and billing files.
    """
    if mode == "r":
        flags = os.O_RDONLY
    elif mode in {"a", "w"}:
        path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT
        flags |= os.O_APPEND if mode == "a" else os.O_TRUNC
    else:
        raise ValueError("private text files support only 'r', 'a', or 'w' mode")
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"refusing to write non-regular file: {path}")
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        return os.fdopen(fd, mode, encoding="utf-8")
    except Exception:
        os.close(fd)
        raise


def open_private_binary(path: Path, mode: str) -> BinaryIO:
    """Open a regular binary file owner-only, refusing symlinks when supported."""
    if mode == "wb":
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    elif mode == "r+b":
        flags = os.O_RDWR
    else:
        raise ValueError("private binary files support only 'wb' or 'r+b' mode")
    path.parent.mkdir(parents=True, exist_ok=True)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"refusing to write non-regular file: {path}")
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        return os.fdopen(fd, mode)
    except Exception:
        os.close(fd)
        raise


def hash_file_range(path: Path, start: int, end: int) -> str:
    """SHA-256 the bytes at ``[start, end]`` inside ``path``."""
    hasher = hashlib.sha256()
    remaining = end - start + 1
    with open(path, "rb") as f:
        f.seek(start)
        while remaining > 0:
            data = f.read(min(remaining, MIB))
            if not data:
                break
            hasher.update(data)
            remaining -= len(data)
    if remaining:
        raise DownloadError(f"could not read completed range {start}-{end}")
    return hasher.hexdigest()


def hash_file(path: Path) -> str:
    """Return the SHA-256 digest of an entire file, including an empty one."""
    hasher = hashlib.sha256()
    with open(path, "rb") as f:
        while data := f.read(MIB):
            hasher.update(data)
    return hasher.hexdigest()


def write_file_at(fd: int, data: bytes, offset: int) -> None:
    """Write all ``data`` at an absolute offset on Unix and Windows.

    ``os.pwrite`` is preferred because it does not mutate the descriptor's
    cursor.  Windows lacks it, so the fallback seeks and writes synchronously;
    callers must not yield between calls that share a descriptor.
    """
    if offset < 0:
        raise ValueError("write offset must be non-negative")
    view = memoryview(data)
    written = 0
    while written < len(view):
        if _PWRITE is not None:
            count = _PWRITE(fd, view[written:], offset + written)
        else:
            os.lseek(fd, offset + written, os.SEEK_SET)
            count = os.write(fd, view[written:])
        if count <= 0:
            raise OSError("positional write made no progress")
        written += count


_FORBIDDEN_FORWARD_HEADERS = {"host", "content-length", "content-range", "transfer-encoding"}
_HEADER_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def parse_headers(values: list[str] | None) -> dict[str, str]:
    """Parse ``Name: value`` header strings; reject Slipstream-managed names."""
    headers: dict[str, str] = {}
    for raw in values or []:
        if ":" not in raw:
            raise argparse.ArgumentTypeError(f"invalid header {raw!r}; expected 'Name: value'")
        name, value = raw.split(":", 1)
        name = name.strip()
        if not name:
            raise argparse.ArgumentTypeError("header name cannot be empty")
        if not _HEADER_NAME.fullmatch(name):
            raise argparse.ArgumentTypeError(f"invalid header name {name!r}")
        if "\r" in value or "\n" in value or "\x00" in value:
            raise argparse.ArgumentTypeError(f"header {name!r} contains unsafe characters")
        if name.lower() in _FORBIDDEN_FORWARD_HEADERS:
            raise argparse.ArgumentTypeError(f"header {name!r} is managed by Slipstream")
        headers[name] = value.strip()
    return headers


def encode_header_values(values: list[str]) -> str:
    """Encode a list of header strings into a url-safe base64 JSON blob."""
    payload = json.dumps(values, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii")
