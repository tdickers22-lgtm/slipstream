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
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException

from .coordinator_scoring import load_metadata, rank_helpers

log = logging.getLogger("slipstream.coordinator")

app = FastAPI(title="Slipstream Coordinator", version="0.2.0")

HELPERS_FILE = Path(os.environ.get("SLIPSTREAM_HELPERS", "helpers.json"))

_HELPERS_CACHE: tuple[str | None, list[str]] = (None, [])
_METADATA_CACHE: tuple[str, dict[str, dict]] = ("", {})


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
    path = os.environ.get("SLIPSTREAM_HELPER_METADATA", "") or ""
    if not path:
        return {}
    p = Path(path).expanduser()
    try:
        key = f"{p.resolve()}:{p.stat().st_mtime_ns}"
    except OSError:
        return {}
    if key != _METADATA_CACHE[0]:
        _METADATA_CACHE = (key, load_metadata(p))
    return _METADATA_CACHE[1]


def ordered_helpers(destination: str | None = None, client_region_hint: str | None = None) -> list[str]:
    """Return helpers from disk, optionally reordered by coordinator scoring."""
    urls = load_helpers()
    meta = _cached_metadata()
    if not meta or not urls:
        return urls
    ranked = rank_helpers(urls, destination=destination, client_region_hint=client_region_hint, metadata=meta)
    return [r.url for r in ranked]


@app.get("/health")
async def health():
    try:
        n = len(load_helpers())
        meta = _cached_metadata()
        return {"status": "ok", "helpers": n, "scoring": bool(meta)}
    except HTTPException:
        return {"status": "degraded", "helpers": 0}


@app.get("/helpers")
async def helpers(
    destination: str | None = None,
    client_region: str | None = None,
):
    return {"helpers": ordered_helpers(destination=destination, client_region_hint=client_region)}


@app.get("/helpers/recommendations")
async def helpers_recommendations(
    destination: str | None = None,
    client_region: str | None = None,
    limit: int = 32,
):
    """Ranked helpers with scores and short rationale strings (debug / UI)."""
    urls = load_helpers()
    meta = _cached_metadata()
    ranked = rank_helpers(
        urls,
        destination=destination,
        client_region_hint=client_region,
        metadata=meta,
    )
    if limit > 0:
        ranked = ranked[:limit]
    return {
        "destination": destination,
        "recommendations": [
            {"url": r.url, "score": r.score, "region": r.region, "reason": r.reason}
            for r in ranked
        ],
    }


def run():
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")
