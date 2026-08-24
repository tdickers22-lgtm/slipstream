"""Slipstream coordinator: returns the list of helpers for a client to use.

Loads ``helpers.json`` (JSON array of helper base URLs). Optional
``SLIPSTREAM_HELPER_METADATA`` JSON file supplies per-helper weights and
reliability counters; :func:`GET /helpers` reorders the list by descending
score when metadata exists (same response shape as before).

Detailed scores and reasons are available from ``GET /helpers/recommendations``.
"""

import json
import logging
import os
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from typing import Optional

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from .billing import billing_log_path, record_billing_event
from . import __version__
from .coordinator_scoring import (
    load_metadata,
    metadata_write_path,
    rank_helpers,
    record_helper_report,
    record_helper_outcome,
    save_metadata,
)

log = logging.getLogger("slipstream.coordinator")

app = FastAPI(title="Slipstream Coordinator", version=__version__, docs_url=None, redoc_url=None)

HELPERS_FILE = Path(os.environ.get("SLIPSTREAM_HELPERS", "helpers.json"))

_HELPERS_CACHE: tuple[str | None, list[str]] = (None, [])
_METADATA_CACHE: tuple[str, dict[str, dict]] = ("", {})


class HelperOutcome(BaseModel):
    """One observed helper outcome from a completed transfer."""

    url: str = Field(min_length=1, max_length=4096)
    success: bool = True
    destination: str | None = Field(default=None, max_length=4096)
    mbps: float | None = Field(default=None, ge=0, le=10_000_000)
    rtt_ms: float | None = Field(default=None, ge=0, le=3_600_000)
    error: str | None = Field(default=None, max_length=2048)


class BillingEvent(BaseModel):
    """Metering row for fleet usage (append-only JSONL on the coordinator)."""

    tenant_id: str | None = Field(default=None, max_length=256)
    org_id: str | None = Field(default=None, max_length=256)
    transfer_id: str | None = Field(default=None, max_length=256)
    direction: Literal["download", "upload"] = "download"
    bytes: int = Field(default=0, ge=0, le=10 * 1024**4)
    resource_url: str | None = Field(default=None, max_length=4096)
    url_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class HelperReport(BaseModel):
    """Self/operator-reported helper metadata for coordinator priors."""

    url: str = Field(min_length=1, max_length=4096)
    region: str | None = Field(default=None, max_length=128)
    provider: str | None = Field(default=None, max_length=128)
    asn: str | None = Field(default=None, max_length=128)
    trusted: bool | None = None
    price_tier: int | None = Field(default=None, ge=0, le=1000)
    healthy: bool | None = True
    load: float | None = Field(default=None, ge=0, le=1)
    mbps: float | None = Field(default=None, ge=0, le=10_000_000)
    rtt_ms: float | None = Field(default=None, ge=0, le=3_600_000)
    max_concurrency: int | None = Field(default=None, ge=1, le=100_000)


def _helpers_cache_key() -> str | None:
    """Cache key for the helpers list; None means skip cache (transient I/O error)."""
    try:
        resolved = str(HELPERS_FILE.resolve())
        if not HELPERS_FILE.exists():
            return f"missing:{resolved}"
        return f"{resolved}:{HELPERS_FILE.stat().st_mtime_ns}"
    except OSError:
        return None


def _invalidate_helpers_cache() -> None:
    """Drop cached helpers so the next read hits disk (errors or bad content)."""
    global _HELPERS_CACHE
    _HELPERS_CACHE = (None, [])


def _validate_helper(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"helper URL must be http(s): {url!r}")
    if not parsed.hostname:
        raise ValueError(f"helper URL has no host: {url!r}")


def load_helpers() -> list[str]:
    """Return helpers from ``helpers.json``, with mtime-based caching."""
    global _HELPERS_CACHE
    key = _helpers_cache_key()
    if key is not None and key == _HELPERS_CACHE[0]:
        return _HELPERS_CACHE[1]

    if not HELPERS_FILE.exists():
        if key is not None:
            _HELPERS_CACHE = (key, [])
        return []
    try:
        data = json.loads(HELPERS_FILE.read_text())
    except json.JSONDecodeError as e:
        log.error("helpers file %s is not valid JSON: %s", HELPERS_FILE, e)
        _invalidate_helpers_cache()
        raise HTTPException(500, f"{HELPERS_FILE} is not valid JSON") from e
    if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
        _invalidate_helpers_cache()
        raise HTTPException(
            500, f"{HELPERS_FILE} must be a JSON array of URL strings"
        )
    for url in data:
        try:
            _validate_helper(url)
        except ValueError as e:
            _invalidate_helpers_cache()
            raise HTTPException(500, str(e)) from e
    if key is not None:
        _HELPERS_CACHE = (key, data)
    return data


def _cached_metadata() -> dict[str, dict]:
    global _METADATA_CACHE
    p = metadata_write_path()
    try:
        key = f"{p.resolve()}:{p.stat().st_mtime_ns}"
    except OSError:
        return {}
    if key != _METADATA_CACHE[0]:
        _METADATA_CACHE = (key, load_metadata(p))
    return _METADATA_CACHE[1]


def ordered_helpers(
    destination: str | None = None,
    client_region_hint: str | None = None,
    client_asn_hint: str | None = None,
    trusted_only: bool = False,
    max_price_tier: int | None = None,
) -> list[str]:
    """Return helpers from disk, optionally reordered by coordinator scoring."""
    urls = load_helpers()
    meta = _cached_metadata()
    if not meta or not urls:
        return urls
    ranked = rank_helpers(
        urls,
        destination=destination,
        client_region_hint=client_region_hint,
        client_asn_hint=client_asn_hint,
        trusted_only=trusted_only,
        max_price_tier=max_price_tier,
        metadata=meta,
    )
    return [r.url for r in ranked]


def _require_report_auth(authorization: Optional[str]) -> None:
    tok = os.environ.get("SLIPSTREAM_COORDINATOR_TOKEN", "").strip()
    if tok and authorization != f"Bearer {tok}":
        raise HTTPException(401, "unauthorized")


@app.get("/health")
async def health():
    try:
        n = len(load_helpers())
        meta = _cached_metadata()
        return {
            "status": "ok",
            "helpers": n,
            "scoring": bool(meta),
            "metadata_helpers": len(meta),
            "control_plane": {
                "ranked_recommendations": True,
                "outcome_history": True,
                "helper_reports": True,
            },
        }
    except HTTPException:
        return {"status": "degraded", "helpers": 0}


@app.get("/helpers")
async def helpers(
    destination: str | None = None,
    client_region: str | None = None,
    client_asn: str | None = None,
    trusted_only: bool = False,
    max_price_tier: int | None = None,
):
    return {
        "helpers": ordered_helpers(
            destination=destination,
            client_region_hint=client_region,
            client_asn_hint=client_asn,
            trusted_only=trusted_only,
            max_price_tier=max_price_tier,
        )
    }


@app.get("/helpers/recommendations")
async def helpers_recommendations(
    destination: str | None = None,
    client_region: str | None = None,
    client_asn: str | None = None,
    trusted_only: bool = False,
    max_price_tier: int | None = None,
    limit: int = 32,
):
    """Ranked helpers with scores and short rationale strings (debug / UI)."""
    urls = load_helpers()
    meta = _cached_metadata()
    ranked = rank_helpers(
        urls,
        destination=destination,
        client_region_hint=client_region,
        client_asn_hint=client_asn,
        trusted_only=trusted_only,
        max_price_tier=max_price_tier,
        metadata=meta,
    )
    if limit > 0:
        ranked = ranked[:limit]
    return {
        "destination": destination,
        "recommendations": [
            {
                "url": r.url,
                "score": r.score,
                "region": r.region,
                "reason": r.reason,
                "metadata": {
                    k: v
                    for k, v in meta.get(r.url.rstrip("/"), {}).items()
                    if k
                    in {
                        "provider",
                        "asn",
                        "trusted",
                        "price_tier",
                        "healthy",
                        "load",
                        "max_concurrency",
                        "reported_at",
                    }
                },
            }
            for r in ranked
        ],
    }


@app.post("/billing/events")
async def billing_events(
    event: BillingEvent,
    authorization: Optional[str] = Header(None),
):
    """Append one billing JSON line when ``SLIPSTREAM_BILLING_LOG`` is set server-side.

    Optional shared secret: set ``SLIPSTREAM_BILLING_TOKEN`` and send
    ``Authorization: Bearer <token>``.
    """
    tok = (
        os.environ.get("SLIPSTREAM_BILLING_TOKEN", "").strip()
        or os.environ.get("SLIPSTREAM_COORDINATOR_TOKEN", "").strip()
    )
    if tok and authorization != f"Bearer {tok}":
        raise HTTPException(401, "unauthorized")
    if billing_log_path() is None:
        raise HTTPException(503, "billing not configured (set SLIPSTREAM_BILLING_LOG)")
    if not event.resource_url and not event.url_sha256:
        raise HTTPException(400, "resource_url or url_sha256 required")
    record_billing_event(
        direction=event.direction,
        bytes_total=event.bytes,
        resource_url=event.resource_url or "",
        url_sha256=event.url_sha256,
        transfer_id=event.transfer_id,
        tenant_id=event.tenant_id,
        org_id=event.org_id,
        extra={"ingest": "coordinator"},
    )
    return {"ok": True}


@app.post("/helpers/outcomes")
async def helper_outcome(
    outcome: HelperOutcome,
    authorization: Optional[str] = Header(None),
):
    """Record one helper outcome so future recommendations can improve."""
    _require_report_auth(authorization)
    url = outcome.url.rstrip("/")
    if url not in {h.rstrip("/") for h in load_helpers()}:
        raise HTTPException(400, "helper URL is not registered")
    p = metadata_write_path()
    metadata = load_metadata(p)
    record_helper_outcome(
        metadata,
        url,
        success=outcome.success,
        destination=outcome.destination,
        mbps=outcome.mbps,
        rtt_ms=outcome.rtt_ms,
        error=outcome.error,
    )
    save_metadata(metadata, p)
    global _METADATA_CACHE
    _METADATA_CACHE = ("", {})
    entry = metadata[url]
    return {
        "ok": True,
        "path": str(p),
        "url": url,
        "successes": entry.get("successes", 0),
        "failures": entry.get("failures", 0),
    }


@app.post("/helpers/reports")
async def helper_report(report: HelperReport, authorization: Optional[str] = Header(None)):
    """Record helper/operator health and policy metadata for ranked recommendations."""
    _require_report_auth(authorization)
    url = report.url.rstrip("/")
    if url not in {h.rstrip("/") for h in load_helpers()}:
        raise HTTPException(400, "helper URL is not registered")
    p = metadata_write_path()
    metadata = load_metadata(p)
    record_helper_report(
        metadata,
        url,
        region=report.region,
        provider=report.provider,
        asn=report.asn,
        trusted=report.trusted,
        price_tier=report.price_tier,
        healthy=report.healthy,
        load=report.load,
        mbps=report.mbps,
        rtt_ms=report.rtt_ms,
        max_concurrency=report.max_concurrency,
    )
    save_metadata(metadata, p)
    global _METADATA_CACHE
    _METADATA_CACHE = ("", {})
    return {"ok": True, "path": str(p), "url": url}


def run():
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    port = int(os.environ.get("PORT", 8000))
    host = os.environ.get("HOST", "127.0.0.1").strip() or "127.0.0.1"
    public_host = host not in {"127.0.0.1", "::1", "localhost"}
    insecure_public = os.environ.get("SLIPSTREAM_INSECURE_PUBLIC", "").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if public_host and not os.environ.get("SLIPSTREAM_COORDINATOR_TOKEN", "").strip() and not insecure_public:
        raise RuntimeError(
            "refusing to expose coordinator mutation APIs without authentication; set "
            "SLIPSTREAM_COORDINATOR_TOKEN or explicit SLIPSTREAM_INSECURE_PUBLIC=1"
        )
    uvicorn.run(app, host=host, port=port, log_level="info")
