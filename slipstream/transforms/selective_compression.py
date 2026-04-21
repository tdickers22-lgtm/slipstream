"""Heuristics for when gzip may beat identity on whole-object transfers.

Range-based chunking must keep ``Accept-Encoding: identity`` so byte offsets
match the manifest. Whole-file direct GETs can optionally allow gzip when a
short sample suggests the payload is worth compressing on the wire.
"""

from __future__ import annotations

import os
import zlib

# Minimum estimated compressibility (0–1) before we allow gzip on whole-file GETs.
_DEFAULT_THRESHOLD = 0.12


def selective_compression_mode() -> str:
    """Env ``SLIPSTREAM_WHOLEFILE_GZIP``: ``off`` | ``auto`` (default) | ``on``."""
    raw = os.environ.get("SLIPSTREAM_WHOLEFILE_GZIP", "auto").strip().lower()
    if raw in {"off", "0", "false", "no", "identity"}:
        return "off"
    if raw in {"on", "1", "true", "yes", "gzip"}:
        return "on"
    return "auto"


def compressibility_score(sample: bytes) -> float:
    """Rough 0–1 score: how much zlib shrinks ``sample`` (higher = more compressible)."""
    if not sample:
        return 0.0
    compressed = zlib.compress(sample, level=6)
    ratio = 1.0 - (len(compressed) / max(len(sample), 1))
    return max(0.0, min(1.0, ratio))


def should_prefer_gzip_whole_object(sample: bytes, *, threshold: float | None = None) -> bool:
    """Whether gzip may reduce wall time for a whole-object response."""
    thr = threshold if threshold is not None else float(
        os.environ.get("SLIPSTREAM_COMPRESS_THRESHOLD", str(_DEFAULT_THRESHOLD))
    )
    return compressibility_score(sample) >= thr
