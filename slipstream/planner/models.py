"""Planner models describing intent, lanes, plans, and live state.

These dataclasses are the vocabulary the Phase 1 planner will use. They are
intentionally independent of the current ``engine`` code so that lanes can be
wrapped incrementally and old paths keep working in parallel.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path


class Direction(str, Enum):
    """Direction of a transfer."""

    DOWNLOAD = "download"
    UPLOAD = "upload"


class LaneKind(str, Enum):
    """High-level kind of lane; richer than ``models.Lane.kind``."""

    DIRECT = "direct"
    REMOTE_HELPER = "remote_helper"
    LOCAL_PEER = "local_peer"
    CACHE = "cache"
    RECEIVER_AWARE = "receiver_aware"
    MULTI_WAN = "multi_wan"


@dataclass
class TransferIntent:
    """What the user is asking Slipstream to move, and where to."""

    direction: Direction
    source_url: str
    target: Path | str
    size_hint: int | None = None
    mode: str = "auto"
    max_helpers: int = 0
    chunk_size: int | None = None
    metadata: dict[str, str] = field(default_factory=dict)


@dataclass
class DeviceContext:
    """What we know about the device that will actually receive the result."""

    hostname: str
    os: str
    downlink_cap_mbps: float | None = None
    uplink_cap_mbps: float | None = None
    writable_bytes_per_s: float | None = None
    on_wifi: bool | None = None
    lan_reachable_peers: int = 0


@dataclass
class LaneCapability:
    """A candidate lane the planner can consider for a transfer."""

    kind: LaneKind
    label: str
    endpoint: str | None = None
    throughput_mbps: float | None = None
    rtt_ms: float | None = None
    setup_cost_s: float = 0.0
    trust_level: str = "unknown"
    tags: tuple[str, ...] = ()
    auth_secret: str | None = None
    #: Local egress IP for a direct lane (multi-WAN); engine binds HTTP here.
    local_bind: str | None = None


@dataclass
class PlanCandidate:
    """A concrete plan: an ordered set of lanes the engine will try."""

    lanes: tuple[LaneCapability, ...]
    rationale: str = ""


@dataclass
class PlanEstimate:
    """Estimated completion cost of a :class:`PlanCandidate`."""

    plan: PlanCandidate
    expected_seconds: float
    variance_seconds: float = 0.0
    #: Mean completion time plus risk aversion λ·√Var(T); used to rank candidates.
    #: ``None`` means callers should fall back to :attr:`expected_seconds`.
    robust_seconds: float | None = None
    confidence: float = 0.5
    breakdown: dict[str, float] = field(default_factory=dict)


@dataclass
class LivePlanState:
    """Snapshot of in-flight plan execution, used by the re-planner."""

    plan: PlanCandidate
    started_at: float
    bytes_done: int = 0
    bytes_total: int = 0
    per_lane_bytes: dict[str, int] = field(default_factory=dict)
    per_lane_errors: dict[str, int] = field(default_factory=dict)
    replans: int = 0
