"""Scored helper ordering for the control plane (blueprint §4.4).

The coordinator still does not own the final lane choice — the local planner
does — but it can rank helpers using static metadata and optional reliability
weights so clients probe the most promising relays first.

Environment:
  SLIPSTREAM_HELPER_METADATA — path to JSON mapping helper URL strings to
    objects: ``{"score": 1.0, "region": "syd", "successes": 10, "failures": 0}``.
    Omitted helpers default to score 1.0, 0 failures.
"""

from __future__ import annotations

import json
import logging
import math
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger("slipstream.coordinator_scoring")

DEFAULT_METADATA_PATH = os.environ.get("SLIPSTREAM_HELPER_METADATA", "")


@dataclass(frozen=True)
class HelperScore:
    """Ranking signal for one helper URL."""

    url: str
    score: float
    region: str | None
    reason: str


def _default_meta() -> dict:
    return {"score": 1.0, "successes": 0, "failures": 0, "region": None}


def load_metadata(path: str | Path | None) -> dict[str, dict]:
    """Load optional per-helper metadata; invalid files yield {}."""
    raw_path = (path or DEFAULT_METADATA_PATH or "").strip()
    if not raw_path:
        return {}
    p = Path(raw_path).expanduser()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError) as e:
        log.warning("could not read helper metadata %s: %s", p, e)
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, dict] = {}
    for k, v in data.items():
        if not isinstance(k, str) or not isinstance(v, dict):
            continue
        m = {**_default_meta(), **v}
        out[k.rstrip("/")] = m
    return out


def _reliability_factor(successes: int, failures: int) -> float:
    """Soft reliability boost/penalty from recorded outcomes."""
    s = max(0, int(successes))
    f = max(0, int(failures))
    # Laplace-smoothed success rate mapped to a mild multiplier in ~[0.85, 1.15].
    rate = (s + 1) / (s + f + 2)
    return 0.85 + 0.30 * rate


def _region_bonus(helper_region: str | None, hint: str | None) -> float:
    if not helper_region or not hint:
        return 1.0
    h = hint.strip().lower()
    r = helper_region.strip().lower()
    if not h or not r:
        return 1.0
    if r in h or h in r:
        return 1.08
    return 1.0


def rank_helpers(
    urls: list[str],
    *,
    destination: str | None = None,
    client_region_hint: str | None = None,
    metadata: dict[str, dict] | None = None,
) -> list[HelperScore]:
    """Return ``urls`` sorted by descending planner usefulness score."""
    meta = metadata if metadata is not None else {}
    dest_host = ""
    if destination:
        try:
            dest_host = (urlparse(destination).hostname or "").lower()
        except ValueError:
            dest_host = ""

    scored: list[HelperScore] = []
    for raw in urls:
        url = raw.rstrip("/")
        m = {**_default_meta(), **meta.get(url, {})}
        base = float(m.get("score", 1.0) or 1.0)
        rel = _reliability_factor(int(m.get("successes", 0) or 0), int(m.get("failures", 0) or 0))
        region = m.get("region")
        if isinstance(region, str):
            region = region.strip() or None
        else:
            region = None

        bonus = _region_bonus(region, client_region_hint)
        # Tiny nudge when destination hostname shares a token with helper host (same CDN / mirror family).
        try:
            helper_host = (urlparse(url).hostname or "").lower()
        except ValueError:
            helper_host = ""
        locality = 1.0
        if dest_host and helper_host and dest_host.split(".")[-2:] == helper_host.split(".")[-2:]:
            locality = 1.03

        total = base * rel * bonus * locality
        if not math.isfinite(total) or total <= 0:
            total = base

        reasons: list[str] = [f"base={base:.2f}", f"reliability={rel:.2f}"]
        if bonus > 1.0:
            reasons.append("region_hint")
        if locality > 1.0:
            reasons.append("domain_similarity")

        scored.append(
            HelperScore(
                url=raw,
                score=total,
                region=region,
                reason=", ".join(reasons),
            )
        )

    scored.sort(key=lambda x: x.score, reverse=True)
    return scored
