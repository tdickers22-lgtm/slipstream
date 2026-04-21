"""Exception types shared across Slipstream transfer code paths."""

from __future__ import annotations


class SlipstreamError(Exception):
    """Base class for Slipstream transfer errors."""


class DownloadError(SlipstreamError):
    """Raised when a download range fetch cannot be completed safely."""


class UploadError(SlipstreamError):
    """Raised when an upload chunk send cannot be completed safely."""
