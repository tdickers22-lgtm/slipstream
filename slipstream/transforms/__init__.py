"""Optional transfer transforms (e.g. selective compression heuristics)."""

from .selective_compression import (
    compressibility_score,
    selective_compression_mode,
    should_prefer_gzip_whole_object,
)

__all__ = [
    "compressibility_score",
    "selective_compression_mode",
    "should_prefer_gzip_whole_object",
]
