"""Core dataclasses describing a Slipstream transfer.

These types intentionally contain only data and pure helpers. All behavior
(fetching, probing, scheduling) lives in the `probes`, `engine`, and `planner`
packages so that each transfer concern can be tested in isolation.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class SourceInfo:
    """Result of resolving a download source URL."""

    final_url: str
    size: int
    supports_ranges: bool
    etag: str | None = None
    last_modified: str | None = None
    cache_control: str | None = None


@dataclass
class DirectProbe:
    """Measurement of the direct-path range fetch capability."""

    ok: bool
    probe_mbps: float = 0.0
    first_byte_ms: float | None = None
    score: float = 0.0
    error: str | None = None
    #: When set, the probe used ``httpx`` bound to this local address (multi-WAN).
    bind_address: str | None = None


@dataclass
class HelperProbe:
    """Measurement of a remote helper's capability for a given destination."""

    url: str
    ok: bool
    health_rtt_ms: float | None = None
    fetch_rtt_ms: float | None = None
    origin_rtt_ms: float | None = None
    origin_probe_mbps: float = 0.0
    probe_mbps: float = 0.0
    probe_bytes: int = 0
    score: float = 0.0
    error: str | None = None
    region: str | None = None
    cache_hit: bool = False
    cache_bytes: int = 0
    cache_sha256: str | None = None
    cache_content_identity: str | None = None
    auth_secret: str | None = None


@dataclass
class RangeChunk:
    """A single contiguous byte range inside a transfer."""

    index: int
    start: int
    end: int
    attempts: int = 0

    @property
    def size(self) -> int:
        return self.end - self.start + 1


@dataclass
class Lane:
    """A candidate transport for moving one or more chunks."""

    kind: str
    label: str
    helper_url: str | None = None
    auth_secret: str | None = None
    #: Socket bind for this lane's HTTP client (multi-WAN direct legs only).
    local_bind: str | None = None
    probe_mbps: float = 0.0
    score: float = 0.0
    region: str | None = None
    chunks_done: int = 0
    bytes_done: int = 0
    errors: int = 0
    elapsed_s: float = 0.0
    cache_hits: int = 0
    # Phase 2.6: track bytes/time that came from a helper cache hit so we
    # can exclude them from post-transfer prior updates. Cache bytes are
    # served at local-disk speed, which is not representative of the
    # lane's real source-fetch throughput and pollutes future planning.
    cache_bytes: int = 0
    cache_elapsed_s: float = 0.0
    active: bool = True
    standby: bool = False

    @property
    def id(self) -> str:
        if self.kind == "direct":
            if self.local_bind:
                return f"direct:{self.local_bind}"
            return "direct"
        return f"helper:{self.helper_url or self.label}"

    @property
    def measured_mbps(self) -> float:
        if self.elapsed_s <= 0:
            return 0.0
        return (self.bytes_done * 8) / (self.elapsed_s * 1e6)

    @property
    def non_cache_mbps(self) -> float:
        """Mbps from real source-fetch work only, excluding cache hits."""
        non_cache_bytes = self.bytes_done - self.cache_bytes
        non_cache_elapsed = self.elapsed_s - self.cache_elapsed_s
        if non_cache_bytes <= 0 or non_cache_elapsed <= 0:
            return 0.0
        return (non_cache_bytes * 8) / (non_cache_elapsed * 1e6)
