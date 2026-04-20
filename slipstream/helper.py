"""Slipstream helper: proxies byte-range requests to a source URL.

One helper runs on each VPS. Clients send (url, start, end) and the helper
streams back exactly those bytes from the source server.
"""

import asyncio
import logging
import os
import socket
from ipaddress import ip_address
from typing import Optional
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import StreamingResponse

log = logging.getLogger("slipstream.helper")

app = FastAPI(title="Slipstream Helper", version="0.1.0")

SHARED_SECRET = os.environ.get("SLIPSTREAM_SECRET", "")

# Connect and read timeouts. read=120s is the max gap between bytes on the
# upstream connection; without it, a dead upstream can hold a helper slot open
# forever. write/pool bounds are for ops hygiene, not correctness.
UPSTREAM_TIMEOUT = httpx.Timeout(connect=10.0, read=120.0, write=60.0, pool=10.0)

METADATA_ADDRESSES = {
    "169.254.169.254",  # AWS, GCP, Azure, DigitalOcean, Hetzner, Oracle, ...
    "fd00:ec2::254",  # AWS IMDS IPv6
}


async def _resolve_addresses(host: str) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


async def _validate_url(url: str) -> None:
    """Reject schemes, hosts, and addresses that could lead to SSRF.

    This is a best-effort check at request time. A malicious upstream can still
    redirect us to a private address via 3xx, so we also set follow_redirects=False
    and manually validate each hop below.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(400, f"unsupported scheme: {parsed.scheme!r}")
    if not parsed.hostname:
        raise HTTPException(400, "URL has no host")

    try:
        addresses = await _resolve_addresses(parsed.hostname)
    except socket.gaierror as e:
        raise HTTPException(400, f"DNS resolution failed: {e}") from e

    for addr in addresses:
        if addr in METADATA_ADDRESSES:
            raise HTTPException(400, "refusing to fetch cloud metadata endpoint")
        try:
            ip = ip_address(addr)
        except ValueError:
            continue
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise HTTPException(400, f"refusing to fetch internal address {addr}")


async def _follow_redirects(
    client: httpx.AsyncClient, url: str, headers: dict, max_hops: int = 5
) -> httpx.Response:
    """Manually follow redirects, re-validating each hop against SSRF rules."""
    for _ in range(max_hops):
        req = client.build_request("GET", url, headers=headers)
        r = await client.send(req, stream=True)
        if r.status_code not in (301, 302, 303, 307, 308):
            return r
        location = r.headers.get("location")
        await r.aclose()
        if not location:
            raise HTTPException(502, f"redirect {r.status_code} without Location header")
        # Resolve relative redirects against the current URL.
        url = str(httpx.URL(url).join(location))
        await _validate_url(url)
    raise HTTPException(502, "too many redirects")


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

    await _validate_url(url)

    # identity encoding is critical: without it, the source may gzip the
    # response and byte ranges become ambiguous between compressed and
    # decompressed bytes.
    req_headers = {
        "Range": f"bytes={start}-{end}",
        "Accept-Encoding": "identity",
    }

    client = httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT, follow_redirects=False)
    try:
        upstream = await _follow_redirects(client, url, req_headers)
    except httpx.HTTPError as e:
        await client.aclose()
        log.warning("upstream error for %s [%d-%d]: %s", url, start, end, e)
        raise HTTPException(502, f"upstream error: {e}") from e
    except HTTPException:
        await client.aclose()
        raise

    # Demand 206 Partial Content. A 200 would mean the source ignored Range
    # and is sending the whole file, which would corrupt adjacent chunks when
    # written at `start`. Fail closed.
    if upstream.status_code != 206:
        status = upstream.status_code
        await upstream.aclose()
        await client.aclose()
        log.warning("upstream did not honor Range for %s: status %d", url, status)
        raise HTTPException(
            502,
            f"source did not honor Range (status {status}); slipstream requires a range-supporting source",
        )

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

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    port = int(os.environ.get("PORT", 8001))
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")
