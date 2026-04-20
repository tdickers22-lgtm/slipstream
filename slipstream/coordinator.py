"""Slipstream coordinator: returns the list of helpers for a client to use.

v1 is intentionally dumb: it reads helpers.json on every request and returns
the full list. ASN-scored selection is future work.
"""

import json
import os
from pathlib import Path

from fastapi import FastAPI

app = FastAPI(title="Slipstream Coordinator", version="0.1.0")

HELPERS_FILE = Path(os.environ.get("SLIPSTREAM_HELPERS", "helpers.json"))


def load_helpers() -> list[str]:
    if not HELPERS_FILE.exists():
        return []
    data = json.loads(HELPERS_FILE.read_text())
    if not isinstance(data, list):
        raise ValueError(f"{HELPERS_FILE} must be a JSON array of URLs")
    return data


@app.get("/health")
async def health():
    return {"status": "ok", "helpers": len(load_helpers())}


@app.get("/helpers")
async def helpers(destination: str | None = None):
    return {"helpers": load_helpers()}


def run():
    import uvicorn

    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")
