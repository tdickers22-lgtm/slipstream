"""Slipstream-aware upload receiver.

This is a small compatible target for sender-to-receiver Slipstream uploads.
It accepts ordinary whole-file PUTs and chunked Content-Range PUTs, assembling
chunks into files under SLIPSTREAM_RECEIVER_DIR.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request, Response

STREAM_CHUNK_SIZE = 64 * 1024
ROOT = Path(os.environ.get("SLIPSTREAM_RECEIVER_DIR", "/tmp/slipstream-receiver")).expanduser()
CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+)$")

app = FastAPI(title="Slipstream Receiver", version="0.1.0")


def _safe_path(name: str) -> Path:
    path = (ROOT / name).resolve()
    root = ROOT.resolve()
    if path != root and root not in path.parents:
        raise HTTPException(400, "invalid upload path")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _merge_ranges(ranges: list[list[int]], new_range: list[int]) -> list[list[int]]:
    ranges = sorted([*ranges, new_range])
    merged: list[list[int]] = []
    for start, end in ranges:
        if not merged or start > merged[-1][1] + 1:
            merged.append([start, end])
        else:
            merged[-1][1] = max(merged[-1][1], end)
    return merged


def _is_complete(ranges: list[list[int]], size: int) -> bool:
    return len(ranges) == 1 and ranges[0] == [0, size - 1]


@app.get("/health")
async def health():
    return {"status": "ok", "dir": str(ROOT)}


@app.options("/{name:path}")
async def options(name: str):
    _safe_path(name)
    return Response(
        status_code=204,
        headers={
            "Allow": "OPTIONS, PUT",
            "Slipstream-Upload": "content-range",
            "Accept-Put-Ranges": "bytes",
        },
    )


@app.post("/_slipstream/upload-probe")
async def upload_probe(request: Request, bytes: int = 262144):
    """Measure client-to-receiver upload throughput without mutating files."""
    if bytes < 1:
        raise HTTPException(400, "bytes must be >= 1")
    received = 0
    t0 = time.perf_counter()
    async for chunk in request.stream():
        if not chunk:
            continue
        received += len(chunk)
        if received > bytes:
            raise HTTPException(400, f"probe body exceeded {bytes} bytes")
    elapsed = time.perf_counter() - t0
    if received != bytes:
        raise HTTPException(400, f"probe short read: got {received} of {bytes} bytes")
    return {
        "status": "ok",
        "bytes": received,
        "elapsed_ms": round(elapsed * 1000, 3),
        "throughput_mbps": round(received * 8 / elapsed / 1e6, 3) if elapsed > 0 else 0,
    }


@app.put("/{name:path}")
async def put_upload(
    name: str,
    request: Request,
    content_range: str | None = Header(None),
    x_slipstream_chunk_sha256: str | None = Header(None),
):
    path = _safe_path(name)
    ROOT.mkdir(parents=True, exist_ok=True)
    hasher = hashlib.sha256()

    if not content_range:
        tmp = path.with_name(path.name + ".tmp")
        received = 0
        with open(tmp, "wb") as f:
            async for chunk in request.stream():
                if not chunk:
                    continue
                received += len(chunk)
                hasher.update(chunk)
                f.write(chunk)
        if x_slipstream_chunk_sha256 and hasher.hexdigest() != x_slipstream_chunk_sha256:
            tmp.unlink(missing_ok=True)
            raise HTTPException(400, "SHA-256 mismatch")
        tmp.replace(path)
        return {"status": "complete", "bytes": received, "sha256": hasher.hexdigest()}

    match = CONTENT_RANGE_RE.match(content_range)
    if not match:
        raise HTTPException(400, "invalid Content-Range")
    start, end, size = map(int, match.groups())
    if end < start or end >= size:
        raise HTTPException(400, "invalid Content-Range bounds")
    expected = end - start + 1

    part = path.with_name(path.name + ".part")
    meta_path = path.with_name(path.name + ".part.json")
    if not part.exists():
        with open(part, "wb") as f:
            f.truncate(size)
    elif part.stat().st_size != size:
        with open(part, "r+b") as f:
            f.truncate(size)

    fd = os.open(part, os.O_WRONLY)
    received = 0
    pos = start
    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            if received + len(chunk) > expected:
                raise HTTPException(400, "upload body exceeded Content-Range")
            os.pwrite(fd, chunk, pos)
            hasher.update(chunk)
            pos += len(chunk)
            received += len(chunk)
    finally:
        os.close(fd)

    if received != expected:
        raise HTTPException(400, f"short upload: got {received} of {expected}")
    digest = hasher.hexdigest()
    if x_slipstream_chunk_sha256 and digest != x_slipstream_chunk_sha256:
        raise HTTPException(400, "SHA-256 mismatch")

    try:
        meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    except json.JSONDecodeError:
        meta = {}
    ranges = _merge_ranges(meta.get("ranges", []), [start, end])
    meta = {
        "size": size,
        "ranges": ranges,
        "updated_at": time.time(),
    }
    meta_path.write_text(json.dumps(meta, indent=2, sort_keys=True))

    if _is_complete(ranges, size):
        part.replace(path)
        meta_path.unlink(missing_ok=True)
        return {"status": "complete", "bytes": received, "sha256": digest}
    return {"status": "partial", "bytes": received, "sha256": digest}


def run() -> None:
    import uvicorn

    port = int(os.environ.get("PORT", 8770))
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")
