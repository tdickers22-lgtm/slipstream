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
    # Phase 2.7: single-lane transfers use ONE chunk. Splitting a single-lane
    # transfer into multiple chunks creates serial connections that each pay
    # fresh TCP slow-start + TLS, making Slipstream strictly slower than a
    # plain curl stream. Multi-lane transfers still need chunks for work
    # stealing; single-lane gets one long connection just like curl does.
    if lanes <= 1:
        return size
    # Phase 2.8: match v1's chunk density for the common case.
    #
    # History: Phase 2.5 bumped small/medium-file multi-lane to ``lanes * 3``
    # to give work-stealing room when one lane ran 10x slower than the
    # others. That was specifically the loopback-peer straggler case -
    # which Phase 2.6 solved another way, by excluding loopback peers from
    # hybrid plans entirely.
    #
    # With that straggler gone, the extra chunks hurt more than they help:
    # each chunk pays fresh Range-request TTFB on a high-RTT helper leg
    # (~800ms each on Sydney), and v1's ``lanes * 2`` -> 2 chunks per lane
    # is plenty of work-stealing headroom for a fleet of roughly balanced
    # helpers. The v1 benchmark at 77 Mbps vs curl's 56 Mbps on this same
    # file used exactly this density (3 lanes, 3-4 chunks total).
    if size <= 300 * MIB:
        target_chunks = min(32, max(lanes * 2, 4))
    elif size <= lanes * MAX_AUTO_CHUNK:
        target_chunks = max(lanes * 2, 2)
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

    effective_min = _effective_min_chunk(size, lanes, target_chunks)
    chunk_size = min(MAX_AUTO_CHUNK, max(effective_min, raw))
    duration_cap = _large_transfer_duration_cap(size, fastest_probe_mbps)
    if duration_cap is not None:
        chunk_size = max(effective_min, min(chunk_size, duration_cap))
    chunk_size = math.ceil(chunk_size / MIB) * MIB
    return min(size, chunk_size)


def _large_transfer_duration_cap(size: int, fastest_probe_mbps: float) -> int | None:
    """Cap GB-class chunk duration so work stealing can correct bad probes.

    For long downloads, the cost of a few extra range requests is smaller than
    the cost of handing a high-RTT helper a giant first chunk that becomes the
    tail of the transfer. The cap is based on the fastest measured lane so
    faster links can still use larger chunks.
    """
    if size < 512 * MIB or fastest_probe_mbps <= 0:
        return None
    if size < 4 * 1024 * MIB:
        target_seconds = 10.0
    elif size < 16 * 1024 * MIB:
        target_seconds = 18.0
    else:
        target_seconds = 30.0
    return max(MIN_AUTO_CHUNK, int((fastest_probe_mbps * 1e6 / 8) * target_seconds))


def _effective_min_chunk(size: int, lanes: int, target_chunks: int) -> int:
    """The smallest chunk size we are willing to use.

    Single-lane transfers keep the classic ``MIN_AUTO_CHUNK`` floor (no
    parallelism benefit). Multi-lane transfers relax down to
    ``ceil(size / target_chunks)`` so the requested chunk count is
    actually achievable, capped below at ``MIN_PARALLEL_CHUNK`` to avoid
    pathological over-fragmentation.
    """
    if lanes <= 1:
        return MIN_AUTO_CHUNK
    per_target = math.ceil(size / max(target_chunks, 1))
    return max(MIN_PARALLEL_CHUNK, min(MIN_AUTO_CHUNK, per_target))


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
