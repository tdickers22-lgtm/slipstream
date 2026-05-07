"""Lane scoring and final lane-set selection.

Scoring converts throughput/latency measurements into a single score that can
be compared across lanes. Lane selection turns probe results into the actual
ordered list of lanes the engine will run.
"""

from __future__ import annotations

from .constants import DIRECT_BYPASS_FACTOR, MIB, SLOW_HELPER_KEEP_FACTOR, SMALL_FILE_THRESHOLD
from .models import DirectProbe, HelperProbe, Lane
from .utils import helper_label


def helper_score(probe_mbps: float, rtt_ms: float | None, size: int) -> float:
    """Rank helpers with throughput first, but penalize high latency.

    For small files, first-byte latency dominates user-visible completion time,
    so the denominator grows faster. For larger files the denominator grows
    slowly and sustained throughput wins.
    """
    rtt = rtt_ms if rtt_ms is not None else 1_000.0
    latency_scale = 100.0 if size <= 16 * MIB else 1_000.0
    return probe_mbps / (1.0 + (rtt / latency_scale))


def helper_probe_to_lane(probe: HelperProbe) -> Lane:
    """Turn a successful helper probe into a helper Lane object."""
    return Lane(
        kind="helper",
        label=helper_label(probe.url),
        helper_url=probe.url,
        auth_secret=probe.auth_secret,
        probe_mbps=probe.probe_mbps,
        score=probe.score,
        region=probe.region,
    )


def _direct_lane(probe: DirectProbe | None) -> Lane | None:
    if not probe or not probe.ok:
        return None
    return Lane(
        kind="direct",
        label="direct",
        probe_mbps=probe.probe_mbps,
        score=probe.score,
    )


def _direct_lanes_from_multi(extra_direct_probes: list[DirectProbe] | None) -> list[Lane]:
    """Materialize one engine lane per successful multi-WAN direct probe."""
    if not extra_direct_probes:
        return []
    out: list[Lane] = []
    for p in extra_direct_probes:
        if not p.ok:
            continue
        label = f"direct@{p.bind_address}" if p.bind_address else "direct"
        out.append(
            Lane(
                kind="direct",
                label=label,
                probe_mbps=p.probe_mbps,
                score=p.score,
                local_bind=p.bind_address,
            )
        )
    return out


def choose_lanes(
    mode: str,
    source_size: int,
    direct_probe: DirectProbe | None,
    helper_probes: list[HelperProbe],
    extra_direct_probes: list[DirectProbe] | None = None,
) -> tuple[list[Lane], str]:
    """Decide which download lanes run, given the chosen mode and probes.

    Returns the ordered lane list and a short human explanation.

    ``extra_direct_probes`` adds parallel direct legs (multi-WAN), each with
    its own socket bind on the engine side.
    """
    multi = _direct_lanes_from_multi(extra_direct_probes)
    direct_lane = _direct_lane(direct_probe)
    helper_lanes = [helper_probe_to_lane(p) for p in helper_probes if p.ok]

    if mode == "direct":
        # Phase 2.7: --mode direct skips the direct probe for speed, so
        # ``direct_lane`` may be None here. Synthesize an unscored direct
        # lane - the user explicitly asked for direct, they don't need
        # probe data to make that choice.
        if multi:
            return multi, "direct mode (multi-WAN)"
        if direct_lane is None:
            direct_lane = Lane(kind="direct", label="direct")
        return [direct_lane], "direct mode"
    if mode == "helpers":
        return helper_lanes, "helpers mode"
    if mode == "hybrid":
        direct_block = multi if multi else ([direct_lane] if direct_lane else [])
        return direct_block + helper_lanes, "hybrid mode"

    # auto: let measurements decide.
    if multi:
        direct_lane = None  # use multi list below
    if not direct_lane and not multi:
        return helper_lanes, "direct path unavailable"
    if not helper_lanes:
        if multi:
            return multi, "no usable helpers (multi-WAN direct only)"
        return [direct_lane], "no usable helpers"

    measured_helpers = [lane for lane in helper_lanes if lane.probe_mbps > 0]
    if not measured_helpers:
        if multi:
            return [*multi, *helper_lanes], "helpers were not measured"
        return [direct_lane, *helper_lanes], "helpers were not measured"

    best_helper = max(measured_helpers, key=lambda lane: lane.score)

    primary_direct = multi[0] if multi else direct_lane
    assert primary_direct is not None

    small_and_direct_wins = (
        source_size <= SMALL_FILE_THRESHOLD
        and primary_direct.score >= best_helper.score * DIRECT_BYPASS_FACTOR
    )
    if small_and_direct_wins:
        return (multi if multi else [direct_lane]), "small file: direct path measured fastest"

    direct_beats_every_helper = (
        primary_direct.probe_mbps > 0
        and best_helper.probe_mbps < primary_direct.probe_mbps / DIRECT_BYPASS_FACTOR
    )
    if direct_beats_every_helper:
        return (multi if multi else [direct_lane]), "direct path measured faster than every helper"

    floor = max(best_helper.probe_mbps * SLOW_HELPER_KEEP_FACTOR, 1.0)
    kept_helpers = [
        lane for lane in helper_lanes if lane.probe_mbps == 0 or lane.probe_mbps >= floor
    ]
    if multi:
        return [*multi, *kept_helpers], "adaptive hybrid (multi-WAN)"
    return [direct_lane, *kept_helpers], "adaptive hybrid"


def choose_upload_lanes(
    mode: str, size: int, helper_probes: list[HelperProbe]
) -> tuple[list[Lane], str]:
    """Decide which upload lanes run, given mode and upload-helper probes."""
    direct_lane = Lane(kind="direct", label="direct")
    helper_lanes = [helper_probe_to_lane(p) for p in helper_probes if p.ok]

    if mode == "direct":
        return [direct_lane], "direct mode"
    if mode == "helpers":
        return helper_lanes, "helpers mode"
    if mode == "hybrid":
        return [direct_lane, *helper_lanes], "hybrid mode"
    if size <= SMALL_FILE_THRESHOLD or not helper_lanes:
        return [direct_lane], "small file or no usable helpers"
    return [direct_lane, *helper_lanes], "adaptive hybrid upload"
