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
from time import time
from urllib.parse import urlparse

log = logging.getLogger("slipstream.coordinator_scoring")

DEFAULT_METADATA_PATH = os.environ.get("SLIPSTREAM_HELPER_METADATA", "")
FALLBACK_METADATA_PATH = "~/.slipstream/helper-metadata.json"
EMA_ALPHA = 0.25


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
    raw_path = str(path or DEFAULT_METADATA_PATH or "").strip()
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


def metadata_write_path(path: str | Path | None = None) -> Path:
    """Path used when the coordinator records helper outcomes."""
    raw = str(path or os.environ.get("SLIPSTREAM_HELPER_METADATA", "") or FALLBACK_METADATA_PATH)
    return Path(raw).expanduser()


def save_metadata(metadata: dict[str, dict], path: str | Path | None = None) -> None:
    """Persist helper metadata atomically."""
    p = metadata_write_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(metadata, indent=2, sort_keys=True))
    tmp.replace(p)


def record_helper_outcome(
    metadata: dict[str, dict],
    url: str,
    *,
    success: bool,
    destination: str | None = None,
    mbps: float | None = None,
    rtt_ms: float | None = None,
    error: str | None = None,
) -> dict[str, dict]:
    """Update metadata with one helper outcome and return the mutated mapping."""
    key = url.rstrip("/")
    entry = {**_default_meta(), **metadata.get(key, {})}
    entry["successes"] = int(entry.get("successes", 0) or 0) + (1 if success else 0)
    entry["failures"] = int(entry.get("failures", 0) or 0) + (0 if success else 1)
    if mbps is not None and mbps > 0:
        entry["mbps_ema"] = _ema(float(entry.get("mbps_ema", 0.0) or 0.0), mbps)
    if rtt_ms is not None and rtt_ms >= 0:
        entry["rtt_ms_ema"] = _ema(float(entry.get("rtt_ms_ema", 0.0) or 0.0), rtt_ms)
    if error:
        entry["last_error"] = error[:240]

    host = _host(destination)
    if host:
        destinations = entry.get("destinations")
        if not isinstance(destinations, dict):
            destinations = {}
        dest = dict(destinations.get(host, {}))
        dest["successes"] = int(dest.get("successes", 0) or 0) + (1 if success else 0)
        dest["failures"] = int(dest.get("failures", 0) or 0) + (0 if success else 1)
        if mbps is not None and mbps > 0:
            dest["mbps_ema"] = _ema(float(dest.get("mbps_ema", 0.0) or 0.0), mbps)
        if rtt_ms is not None and rtt_ms >= 0:
            dest["rtt_ms_ema"] = _ema(float(dest.get("rtt_ms_ema", 0.0) or 0.0), rtt_ms)
        destinations[host] = dest
        entry["destinations"] = destinations

    metadata[key] = entry
    return metadata


def record_helper_report(
    metadata: dict[str, dict],
    url: str,
    *,
    region: str | None = None,
    provider: str | None = None,
    asn: str | None = None,
    trusted: bool | None = None,
    price_tier: int | None = None,
    healthy: bool | None = None,
    load: float | None = None,
    mbps: float | None = None,
    rtt_ms: float | None = None,
    max_concurrency: int | None = None,
) -> dict[str, dict]:
    """Update helper control-plane metadata from a helper/operator report."""
    key = url.rstrip("/")
    entry = {**_default_meta(), **metadata.get(key, {})}
    for field, value in (("region", region), ("provider", provider), ("asn", asn)):
        if value is not None and str(value).strip():
            entry[field] = str(value).strip()
    if trusted is not None:
        entry["trusted"] = bool(trusted)
    if price_tier is not None:
        entry["price_tier"] = max(0, int(price_tier))
    if healthy is not None:
        entry["healthy"] = bool(healthy)
    if load is not None:
        entry["load"] = min(1.0, max(0.0, float(load)))
    if max_concurrency is not None:
        entry["max_concurrency"] = max(0, int(max_concurrency))
    if mbps is not None and mbps > 0:
        entry["mbps_ema"] = _ema(float(entry.get("mbps_ema", 0.0) or 0.0), mbps)
    if rtt_ms is not None and rtt_ms >= 0:
        entry["rtt_ms_ema"] = _ema(float(entry.get("rtt_ms_ema", 0.0) or 0.0), rtt_ms)
    entry["reported_at"] = time()
    metadata[key] = entry
    return metadata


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


def _asn_bonus(helper_asn: str | None, hint: str | None) -> float:
    if not helper_asn or not hint:
        return 1.0
    return 1.06 if str(helper_asn).strip().lower() == str(hint).strip().lower() else 1.0


def _ema(old: float, new: float) -> float:
    if old <= 0:
        return float(new)
    return (EMA_ALPHA * float(new)) + ((1.0 - EMA_ALPHA) * old)


def _host(url: str | None) -> str:
    if not url:
        return ""
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def _throughput_factor(mbps: float | None) -> float:
    if not mbps or mbps <= 0:
        return 1.0
    # Mild boost: enough to order known fast helpers first without hard-coding
    # a final transfer decision into the coordinator.
    return min(1.35, 0.95 + math.log10(max(1.0, mbps)) * 0.08)


def _load_factor(load: float | None) -> float:
    if load is None:
        return 1.0
    try:
        v = min(1.0, max(0.0, float(load)))
    except (TypeError, ValueError):
        return 1.0
    # A saturated helper should still be available, but ranked behind lower-load
    # helpers so clients spend probe budget on the fleet members most likely to help.
    return 1.0 - 0.30 * v


def rank_helpers(
    urls: list[str],
    *,
    destination: str | None = None,
    client_region_hint: str | None = None,
    client_asn_hint: str | None = None,
    trusted_only: bool = False,
    max_price_tier: int | None = None,
    metadata: dict[str, dict] | None = None,
) -> list[HelperScore]:
    """Return ``urls`` sorted by descending planner usefulness score."""
    meta = metadata if metadata is not None else {}
    dest_host = _host(destination)

    scored: list[HelperScore] = []
    for raw in urls:
        url = raw.rstrip("/")
        m = {**_default_meta(), **meta.get(url, {})}
        if m.get("blacklisted"):
            continue
        if m.get("healthy") is False:
            continue
        if trusted_only and not bool(m.get("trusted", False)):
            continue
        if max_price_tier is not None:
            try:
                price_tier = int(m.get("price_tier", 0) or 0)
            except (TypeError, ValueError):
                price_tier = 0
            if price_tier > max_price_tier:
                continue
        base = float(m.get("score", 1.0) or 1.0)
        rel = _reliability_factor(int(m.get("successes", 0) or 0), int(m.get("failures", 0) or 0))
        region = m.get("region")
        if isinstance(region, str):
            region = region.strip() or None
        else:
            region = None

        bonus = _region_bonus(region, client_region_hint)
        asn_bonus = _asn_bonus(m.get("asn"), client_asn_hint)
        # Tiny nudge when destination hostname shares a token with helper host (same CDN / mirror family).
        try:
            helper_host = (urlparse(url).hostname or "").lower()
        except ValueError:
            helper_host = ""
        locality = 1.0
        if dest_host and helper_host and dest_host.split(".")[-2:] == helper_host.split(".")[-2:]:
            locality = 1.03

        throughput = _throughput_factor(float(m.get("mbps_ema", 0.0) or 0.0))
        load_factor = _load_factor(m.get("load"))
        dest_rel = 1.0
        dest_throughput = 1.0
        destinations = m.get("destinations")
        if dest_host and isinstance(destinations, dict):
            dest = destinations.get(dest_host)
            if isinstance(dest, dict):
                dest_rel = _reliability_factor(
                    int(dest.get("successes", 0) or 0),
                    int(dest.get("failures", 0) or 0),
                )
                dest_throughput = _throughput_factor(float(dest.get("mbps_ema", 0.0) or 0.0))

        total = (
            base
            * rel
            * bonus
            * asn_bonus
            * locality
            * throughput
            * load_factor
            * dest_rel
            * dest_throughput
        )
        if not math.isfinite(total) or total <= 0:
            total = base

        reasons: list[str] = [f"base={base:.2f}", f"reliability={rel:.2f}"]
        if throughput > 1.0:
            reasons.append(f"throughput={throughput:.2f}")
        if load_factor != 1.0:
            reasons.append(f"load={load_factor:.2f}")
        if dest_rel != 1.0:
            reasons.append(f"dest_reliability={dest_rel:.2f}")
        if dest_throughput > 1.0:
            reasons.append(f"dest_throughput={dest_throughput:.2f}")
        if bonus > 1.0:
            reasons.append("region_hint")
        if asn_bonus > 1.0:
            reasons.append("asn_hint")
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
