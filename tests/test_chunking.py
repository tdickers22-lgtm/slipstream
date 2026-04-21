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

    def test_auto_clamps_to_min(self) -> None:
        assert choose_chunk_size(size=200 * MIB, lane_count=1, requested=None) >= MIN_AUTO_CHUNK

    def test_auto_clamps_to_max(self) -> None:
        size = 10 * 1024 * MIB
        assert choose_chunk_size(size=size, lane_count=1, requested=None) <= MAX_AUTO_CHUNK

    def test_result_is_whole_mib(self) -> None:
        chunk = choose_chunk_size(size=500 * MIB, lane_count=4, requested=None)
        assert chunk % MIB == 0

    def test_size_smaller_than_min_chunk_caps_at_file(self) -> None:
        assert choose_chunk_size(size=1 * MIB, lane_count=1, requested=None) == 1 * MIB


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
