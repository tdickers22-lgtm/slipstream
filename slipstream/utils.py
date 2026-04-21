"""Small pure helpers shared across CLI, engine, and manifest code."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from .constants import KIB, MIB
from .errors import DownloadError


def safe_filename(url: str) -> str:
    """Derive a safe output filename from a URL.

    Strips NUL, leading dots, and any path traversal components. Falls back to
    ``"download"`` when the URL's path does not yield a usable name.
    """
    name = Path(urlparse(url).path).name
    name = name.strip().replace("\x00", "").lstrip(".")
    if not name or "/" in name or os.sep in name:
        return "download"
    return name


def helper_label(url: str) -> str:
    """Short human label for a helper URL (host[:port] when available)."""
    parsed = urlparse(url)
    return parsed.netloc or url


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


def atomic_write_json(path: Path, data: dict) -> None:
    """Write ``data`` to ``path`` atomically via a temp file + rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    tmp.replace(path)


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


_FORBIDDEN_FORWARD_HEADERS = {"host", "content-length", "content-range", "transfer-encoding"}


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
        if name.lower() in _FORBIDDEN_FORWARD_HEADERS:
            raise argparse.ArgumentTypeError(f"header {name!r} is managed by Slipstream")
        headers[name] = value.strip()
    return headers


def encode_header_values(values: list[str]) -> str:
    """Encode a list of header strings into a url-safe base64 JSON blob."""
    payload = json.dumps(values, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii")
