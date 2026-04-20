"""Slipstream coordinator: returns the list of helpers for a client to use.

v1 is intentionally dumb: it reads helpers.json on every request and returns
the full list. ASN-scored selection is future work.
"""

import json
import logging
import os
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException

log = logging.getLogger("slipstream.coordinator")

app = FastAPI(title="Slipstream Coordinator", version="0.1.0")

HELPERS_FILE = Path(os.environ.get("SLIPSTREAM_HELPERS", "helpers.json"))


def _validate_helper(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"helper URL must be http(s): {url!r}")
    if not parsed.hostname:
        raise ValueError(f"helper URL has no host: {url!r}")


def load_helpers() -> list[str]:
    if not HELPERS_FILE.exists():
        return []
    try:
        data = json.loads(HELPERS_FILE.read_text())
    except json.JSONDecodeError as e:
        log.error("helpers file %s is not valid JSON: %s", HELPERS_FILE, e)
        raise HTTPException(500, f"{HELPERS_FILE} is not valid JSON") from e
    if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
        raise HTTPException(
            500, f"{HELPERS_FILE} must be a JSON array of URL strings"
        )
    for url in data:
        try:
            _validate_helper(url)
        except ValueError as e:
            raise HTTPException(500, str(e)) from e
    return data


@app.get("/health")
async def health():
    try:
        return {"status": "ok", "helpers": len(load_helpers())}
    except HTTPException:
        return {"status": "degraded", "helpers": 0}


@app.get("/helpers")
async def helpers(destination: str | None = None):
    return {"helpers": load_helpers()}


def run():
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")
