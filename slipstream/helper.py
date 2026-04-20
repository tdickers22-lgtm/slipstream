"""Slipstream helper: proxies byte-range requests to a source URL.

One helper runs on each VPS. Clients send (url, start, end) and the helper
streams back exactly those bytes from the source server.
"""

import os
from typing import Optional

import httpx
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import StreamingResponse

app = FastAPI(title="Slipstream Helper", version="0.1.0")

SHARED_SECRET = os.environ.get("SLIPSTREAM_SECRET", "")
UPSTREAM_TIMEOUT = httpx.Timeout(connect=10.0, read=None, write=None, pool=10.0)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/fetch")
async def fetch(
    url: str = Query(..., description="absolute source URL"),
    start: int = Query(..., ge=0),
    end: int = Query(..., ge=0),
    authorization: Optional[str] = Header(None),
):
    if SHARED_SECRET and authorization != f"Bearer {SHARED_SECRET}":
        raise HTTPException(401, "unauthorized")

    if end < start:
        raise HTTPException(400, "end must be >= start")

    # identity encoding is critical: without it, the source may gzip the response
    # and byte ranges become ambiguous between compressed and decompressed bytes.
    headers = {"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"}

    client = httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT, follow_redirects=True)
    try:
        req = client.build_request("GET", url, headers=headers)
        upstream = await client.send(req, stream=True)
    except httpx.HTTPError as e:
        await client.aclose()
        raise HTTPException(502, f"upstream error: {e}") from e

    if upstream.status_code not in (200, 206):
        status = upstream.status_code
        await upstream.aclose()
        await client.aclose()
        raise HTTPException(502, f"upstream returned {status}")

    async def stream():
        # aiter_raw (not aiter_bytes) yields undecoded wire bytes. We never want
        # httpx to decompress: if the source ignores identity and gzips anyway,
        # partial ranges aren't valid gzip streams and decoding would fail.
        try:
            async for chunk in upstream.aiter_raw(chunk_size=65536):
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(stream(), media_type="application/octet-stream")


def run():
    import uvicorn

    port = int(os.environ.get("PORT", 8001))
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")
