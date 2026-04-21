"""Chunk-plan math: choosing chunk sizes and slicing the byte range."""

from __future__ import annotations

import math

from .constants import MAX_AUTO_CHUNK, MIB, MIN_AUTO_CHUNK, TARGET_CHUNKS_PER_HELPER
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
    * Snaps the final value to a whole MiB and clamps to ``[MIN, MAX]``.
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

    chunk_size = min(MAX_AUTO_CHUNK, max(MIN_AUTO_CHUNK, raw))
    chunk_size = math.ceil(chunk_size / MIB) * MIB
    return min(size, chunk_size)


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
