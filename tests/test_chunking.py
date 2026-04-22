"""Regression tests for chunk sizing + range slicing."""

from __future__ import annotations

import pytest

from slipstream.chunking import build_chunks, choose_chunk_size
from slipstream.constants import MAX_AUTO_CHUNK, MIB, MIN_AUTO_CHUNK


class TestChooseChunkSize:
    def test_honors_explicit_request(self) -> None:
        assert choose_chunk_size(size=100 * MIB, lane_count=3, requested=8 * MIB) == 8 * MIB

    def test_requested_capped_to_file_size(self) -> None:
        assert choose_chunk_size(size=4 * MIB, lane_count=1, requested=64 * MIB) == 4 * MIB

    def test_auto_respects_min_on_big_multi_lane(self) -> None:
        """MIN_AUTO_CHUNK is a floor for multi-lane chunks when per-lane
        size exceeds it; small multi-lane files intentionally go smaller
        to maximize work-stealing parallelism (Phase 2.1-2.5)."""
        size = 2 * 1024 * MIB
        assert choose_chunk_size(size=size, lane_count=4, requested=None) >= MIN_AUTO_CHUNK

    def test_auto_clamps_to_max_multi_lane(self) -> None:
        """MAX ceiling applies when we're actually splitting for parallelism."""
        size = 10 * 1024 * MIB
        assert choose_chunk_size(size=size, lane_count=4, requested=None) <= MAX_AUTO_CHUNK

    def test_single_lane_returns_whole_file(self) -> None:
        """Phase 2.7: a single-lane transfer gets one chunk = the whole file.

        Splitting a single-lane transfer creates serial connections that
        each pay fresh TCP slow-start, making Slipstream strictly slower
        than a plain curl stream.
        """
        size = 500 * MIB
        assert choose_chunk_size(size=size, lane_count=1, requested=None) == size

    def test_result_is_whole_mib(self) -> None:
        chunk = choose_chunk_size(size=500 * MIB, lane_count=4, requested=None)
        assert chunk % MIB == 0

    def test_gb_multilane_caps_chunk_duration(self) -> None:
        chunk = choose_chunk_size(
            size=1024 * MIB,
            lane_count=3,
            requested=None,
            fastest_probe_mbps=60.0,
        )
        chunks = (1024 * MIB) // chunk + (1 if (1024 * MIB) % chunk else 0)

        assert chunk < MAX_AUTO_CHUNK
        assert chunks >= 12

    def test_size_smaller_than_min_chunk_caps_at_file(self) -> None:
        assert choose_chunk_size(size=1 * MIB, lane_count=1, requested=None) == 1 * MIB


class TestAdaptiveMinForParallelism:
    """Phase 2.1: MIN_AUTO_CHUNK must not starve multi-lane parallelism."""

    def test_27mb_3lane_gets_multiple_chunks(self) -> None:
        """Regression: 27 MB file with 3 lanes used to yield 1 chunk. Now 3."""
        size = 27 * MIB
        chunk_size = choose_chunk_size(size=size, lane_count=3, requested=None)
        chunks = size // chunk_size + (1 if size % chunk_size else 0)
        assert chunks >= 3, f"expected >=3 chunks, got {chunks} (chunk_size={chunk_size})"

    def test_10mb_3lane_still_splits(self) -> None:
        size = 10 * MIB
        chunk_size = choose_chunk_size(size=size, lane_count=3, requested=None)
        chunks = size // chunk_size + (1 if size % chunk_size else 0)
        assert chunks >= 3

    def test_single_lane_keeps_classic_min(self) -> None:
        """Single-lane transfer has no parallelism, so classic MIN applies."""
        from slipstream.constants import MIN_AUTO_CHUNK

        chunk_size = choose_chunk_size(size=27 * MIB, lane_count=1, requested=None)
        assert chunk_size >= min(27 * MIB, MIN_AUTO_CHUNK) - MIB  # whole-MiB rounding


class TestWorkStealingHeadroom:
    """Phase 2.8: chunks >= lanes * 2 gives enough work-stealing room for
    balanced-lane fleets without paying extra Range-request TTFB on every
    chunk. v1 had ``lanes`` chunks which was slightly too tight; Phase 2.5
    briefly tried ``lanes * 3`` which was too loose on high-RTT helpers.
    """

    def test_27mb_3lane_gets_at_least_lanes_chunks(self) -> None:
        """Regression for Phase 2.1: a small multi-lane transfer must still
        give every lane something to pull, even if that means chunks below
        ``MIN_AUTO_CHUNK``."""
        size = 27 * MIB
        chunk_size = choose_chunk_size(size=size, lane_count=3, requested=None)
        chunks = size // chunk_size + (1 if size % chunk_size else 0)
        assert chunks >= 3, f"expected >=3 chunks, got {chunks} (chunk_size={chunk_size})"

    def test_100mb_3lane_has_headroom(self) -> None:
        size = 100 * MIB
        chunk_size = choose_chunk_size(size=size, lane_count=3, requested=None)
        chunks = size // chunk_size + (1 if size % chunk_size else 0)
        assert chunks >= 6

    def test_small_fast_file_capped_at_32_chunks(self) -> None:
        """Don't over-fragment trivially tiny files."""
        size = 5 * MIB
        chunk_size = choose_chunk_size(size=size, lane_count=10, requested=None)
        chunks = size // chunk_size + (1 if size % chunk_size else 0)
        assert chunks <= 32

    def test_134mb_2lane_gets_lanes_times_two(self) -> None:
        """Phase 2.8: ``lanes * 2`` for the 300 MiB branch means 2 lanes
        yields at least 4 chunks - enough work-stealing room without over-
        fragmenting on high-RTT helpers."""
        size = 134 * MIB
        chunk_size = choose_chunk_size(size=size, lane_count=2, requested=None)
        chunks = size // chunk_size + (1 if size % chunk_size else 0)
        assert chunks >= 4, f"expected >=4 chunks, got {chunks} (chunk_size={chunk_size})"

    def test_134mb_3lane_matches_v1_density(self) -> None:
        """The v1 benchmark that delivered 77 Mbps vs curl's 56 Mbps on
        this file used roughly 3-6 chunks; anything higher paid extra
        Range-request TTFB per chunk that hurt on a Sydney->source leg."""
        size = 134 * MIB
        chunk_size = choose_chunk_size(size=size, lane_count=3, requested=None)
        chunks = size // chunk_size + (1 if size % chunk_size else 0)
        assert 3 <= chunks <= 8, f"expected 3-8 chunks, got {chunks} (chunk_size={chunk_size})"

    def test_256mb_3lane_gets_lanes_times_two(self) -> None:
        size = 256 * MIB
        chunk_size = choose_chunk_size(size=size, lane_count=3, requested=None)
        chunks = size // chunk_size + (1 if size % chunk_size else 0)
        assert chunks >= 6


class TestBuildChunks:
    def test_all_chunks_cover_exact_range(self) -> None:
        chunks = build_chunks(size=100, chunk_size=30)
        assert chunks[0].start == 0
        assert chunks[-1].end == 99
        for prev, nxt in zip(chunks, chunks[1:]):
            assert nxt.start == prev.end + 1

    @pytest.mark.parametrize("size,chunk_size", [(10, 10), (10, 3), (1, 1), (256, 64)])
    def test_total_bytes_equal_size(self, size: int, chunk_size: int) -> None:
        chunks = build_chunks(size=size, chunk_size=chunk_size)
        total = sum(c.size for c in chunks)
        assert total == size

    def test_empty_size_returns_empty(self) -> None:
        assert build_chunks(size=0, chunk_size=64) == []

    def test_indices_are_contiguous(self) -> None:
        chunks = build_chunks(size=1000, chunk_size=100)
        assert [c.index for c in chunks] == list(range(10))
