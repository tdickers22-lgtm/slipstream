"""Slipstream: adaptive transfer optimizer for long-haul downloads and uploads."""

from __future__ import annotations

__version__ = "0.3.0"

from .errors import DownloadError, SlipstreamError, UploadError
from .models import DirectProbe, HelperProbe, Lane, RangeChunk, SourceInfo

__all__ = [
    "DirectProbe",
    "DownloadError",
    "HelperProbe",
    "Lane",
    "RangeChunk",
    "SlipstreamError",
    "SourceInfo",
    "UploadError",
    "__version__",
]
