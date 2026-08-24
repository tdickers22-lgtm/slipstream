"""Deterministic fake origin + coordinator + helper + peer (ASGI).

Used with ``httpx.ASGITransport`` so integration tests need no loopback TCP.
All URLs are under ``http://testserver/`` when paired with ASGI transport.
"""

from __future__ import annotations

import re
import hashlib

from fastapi import FastAPI, HTTPException, Query, Request
from starlette.responses import Response


def build_mesh_app(
    payload: bytes,
    *,
    h1_fail_fetch_once_on_number: int | None = None,
) -> FastAPI:
    """Return a FastAPI app serving ``payload`` from ``/file`` plus test lanes.

    ``h1_fail_fetch_once_on_number``: if set, the Nth request to ``/h1/fetch``
    returns HTTP 503 once (fault-injection for chunk retry tests). The first
    request is usually a probe fetch; count includes probes.
    """

    size = len(payload)
    etag = f'"{hashlib.sha256(payload).hexdigest()}"'
    state: dict = {"fetch_n": 0, "failed_once": False}

    app = FastAPI()

    @app.head("/file")
    async def head_file() -> Response:
        return Response(
            status_code=200,
            headers={
                "content-length": str(size),
                "accept-ranges": "bytes",
                "etag": etag,
            },
        )

    @app.get("/file")
    async def get_file(request: Request) -> Response:
        range_h = request.headers.get("range")
        if not range_h:
            return Response(
                content=payload,
                media_type="application/octet-stream",
                headers={"content-length": str(size), "etag": etag},
            )
        m = re.match(r"bytes=(\d+)-(\d+)", range_h)
        if not m:
            raise HTTPException(416, "bad range")
        a, b = int(m.group(1)), int(m.group(2))
        chunk = payload[a : b + 1]
        headers = {
            "content-length": str(len(chunk)),
            "content-range": f"bytes {a}-{b}/{size}",
            "etag": etag,
        }
        return Response(
            content=chunk,
            status_code=206,
            headers=headers,
            media_type="application/octet-stream",
        )

    @app.get("/coord/helpers")
    async def coord_helpers(destination: str | None = None) -> dict:
        return {
            "helpers": [
                "http://testserver/h1",
            ]
        }

    @app.get("/h1/health")
    async def h1_health() -> dict:
        return {"status": "ok", "region": "test"}

    @app.get("/h1/fetch")
    async def h1_fetch(
        url: str = Query(...),
        start: int = Query(..., ge=0),
        end: int = Query(..., ge=0),
    ) -> Response:
        if "/file" not in url:
            raise HTTPException(400, "expected origin url")
        if end < start:
            raise HTTPException(400, "bad range")
        state["fetch_n"] += 1
        if (
            h1_fail_fetch_once_on_number is not None
            and not state["failed_once"]
            and state["fetch_n"] == h1_fail_fetch_once_on_number
        ):
            state["failed_once"] = True
            raise HTTPException(503, "injected transient helper failure")
        chunk = payload[start : end + 1]
        return Response(
            content=chunk,
            media_type="application/octet-stream",
            headers={
                "x-slipstream-source-content-range": f"bytes {start}-{end}/{size}",
                "x-slipstream-source-etag": etag,
            },
        )

    @app.get("/h1/probe")
    async def h1_probe() -> Response:
        return Response(status_code=404)

    @app.get("/peer/health")
    async def peer_health() -> dict:
        return {"status": "ok", "region": "lan-test"}

    @app.get("/peer/auth-check")
    async def peer_auth_check() -> dict:
        return {"authenticated": True}

    @app.get("/peer/probe")
    async def peer_probe(
        url: str = Query(...),
        probe_bytes: int = Query(..., ge=1, alias="bytes"),
    ) -> dict:
        n = min(probe_bytes, size)
        return {"bytes": n, "throughput_mbps": 150.0, "first_byte_ms": 0.2}

    @app.get("/peer/self-probe")
    async def peer_self_probe(bytes: int = Query(..., ge=1, le=4 * 1024 * 1024)) -> Response:
        return Response(content=b"\x00" * bytes, media_type="application/octet-stream")

    @app.get("/peer/fetch")
    async def peer_fetch(
        url: str = Query(...),
        start: int = Query(..., ge=0),
        end: int = Query(..., ge=0),
    ) -> Response:
        if "/file" not in url:
            raise HTTPException(400, "expected origin url")
        if end < start:
            raise HTTPException(400, "bad range")
        chunk = payload[start : end + 1]
        return Response(
            content=chunk,
            media_type="application/octet-stream",
            headers={
                "x-slipstream-source-content-range": f"bytes {start}-{end}/{size}",
                "x-slipstream-source-etag": etag,
            },
        )

    return app
