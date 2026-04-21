"""Chunk-plan math: choosing chunk sizes and slicing the byte range."""

from __future__ import annotations

import math

from .constants import (
    MAX_AUTO_CHUNK,
    MIB,
    MIN_AUTO_CHUNK,
    MIN_PARALLEL_CHUNK,
    TARGET_CHUNKS_PER_HELPER,
)
from .models import RangeChunk


def choose_chunk_size(
    size: int,
    lane_count: int,
    requested: int | None,
    fastest_probe_mbps: float = 0.0,
) -> int:
    """Pick an auto chunk size that balances parallelism and setup overhead.

    * Honors an explicit ``requested`` size (capped to the file size).
    * Targets enough chunks to feed every lane plus work-stealing headroom.
    * Keeps each chunk large enough to amortize connection setup on fast
      long-haul lanes by requiring ~2-4 seconds worth of probe throughput.
    * **Relaxes ``MIN_AUTO_CHUNK`` when enforcing it would give fewer chunks
      than lanes.** This is Phase 2.1: on a 27 MB file with 3 lanes we want
      ~9 MB chunks so every lane can pull, not a single 32 MB chunk that
      one lane monopolizes.
    * Snaps the final value to a whole MiB and clamps to ``[effective_min, MAX]``.
    """
    if requested:
        return min(size, requested)

    lanes = max(lane_count, 1)
    if size <= lanes * MAX_AUTO_CHUNK:
        target_chunks = lanes
    elif size <= 1024 * MIB:
        target_chunks = lanes * 2
    elif size <= 4 * 1024 * MIB:
        target_chunks = lanes * 4
    else:
        target_chunks = lanes * TARGET_CHUNKS_PER_HELPER * 4

    raw = math.ceil(size / target_chunks)
    if fastest_probe_mbps > 0:
        target_seconds = 4.0 if size >= 1024 * MIB else 2.0
        measured_bytes = int((fastest_probe_mbps * 1e6 / 8) * target_seconds)
        raw = max(raw, measured_bytes)

    effective_min = _effective_min_chunk(size, lanes)
    chunk_size = min(MAX_AUTO_CHUNK, max(effective_min, raw))
    chunk_size = math.ceil(chunk_size / MIB) * MIB
    return min(size, chunk_size)


def _effective_min_chunk(size: int, lanes: int) -> int:
    """The smallest chunk size we are willing to use.

    For single-lane transfers we keep the classic ``MIN_AUTO_CHUNK`` floor
    because there is no parallelism benefit to splitting smaller. For
    multi-lane transfers we relax down to ``ceil(size / lanes)`` so every
    lane gets at least one chunk, capped at ``MIN_PARALLEL_CHUNK`` to avoid
    pathological over-fragmentation of very small files.
    """
    if lanes <= 1:
        return MIN_AUTO_CHUNK
    per_lane = math.ceil(size / lanes)
    return max(MIN_PARALLEL_CHUNK, min(MIN_AUTO_CHUNK, per_lane))


def build_chunks(size: int, chunk_size: int) -> list[RangeChunk]:
    """Slice ``[0, size)`` into contiguous chunks of at most ``chunk_size``."""
    chunks: list[RangeChunk] = []
    start = 0
    index = 0
    while start < size:
        end = min(size - 1, start + chunk_size - 1)
        chunks.append(RangeChunk(index=index, start=start, end=end))
        start = end + 1
        index += 1
    return chunks
