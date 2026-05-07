"""Slipstream-aware upload receiver.

This is a small compatible target for sender-to-receiver Slipstream uploads.
It accepts ordinary whole-file PUTs and chunked Content-Range PUTs, assembling
chunks into files under SLIPSTREAM_RECEIVER_DIR.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from pathlib import Path
from weakref import WeakKeyDictionary

from fastapi import FastAPI, Header, HTTPException, Request, Response

STREAM_CHUNK_SIZE = 64 * 1024
ROOT = Path(os.environ.get("SLIPSTREAM_RECEIVER_DIR", "/tmp/slipstream-receiver")).expanduser()
CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+)$")
_UPLOAD_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[Path, asyncio.Lock]] = (
    WeakKeyDictionary()
)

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


def _upload_lock_for(path: Path) -> asyncio.Lock:
    """Return a per-event-loop async lock for one receiver output path."""
    loop = asyncio.get_running_loop()
    locks = _UPLOAD_LOCKS.get(loop)
    if locks is None:
        locks = {}
        _UPLOAD_LOCKS[loop] = locks
    key = path.resolve()
    lock = locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        locks[key] = lock
    return lock


def _chunk_staging_path(path: Path, start: int, end: int) -> Path:
    return path.with_name(f"{path.name}.{start}-{end}.{os.getpid()}.{time.time_ns()}.chunk.tmp")


def _read_meta(meta_path: Path) -> dict:
    try:
        meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    except (json.JSONDecodeError, OSError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _meta_ranges(meta: dict) -> list[list[int]]:
    raw_ranges = meta.get("ranges", [])
    if not isinstance(raw_ranges, list):
        return []
    ranges: list[list[int]] = []
    for item in raw_ranges:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        try:
            start, end = int(item[0]), int(item[1])
        except (TypeError, ValueError):
            continue
        if start <= end:
            ranges.append([start, end])
    return ranges


def _atomic_write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    tmp.replace(path)


def _commit_verified_chunk(
    *,
    staged_path: Path,
    part_path: Path,
    meta_path: Path,
    final_path: Path,
    start: int,
    end: int,
    size: int,
) -> str:
    if not part_path.exists():
        with open(part_path, "wb") as f:
            f.truncate(size)
    elif part_path.stat().st_size != size:
        with open(part_path, "r+b") as f:
            f.truncate(size)

    fd = os.open(part_path, os.O_WRONLY)
    pos = start
    try:
        with open(staged_path, "rb") as f:
            while True:
                data = f.read(STREAM_CHUNK_SIZE)
                if not data:
                    break
                os.pwrite(fd, data, pos)
                pos += len(data)
    finally:
        os.close(fd)

    meta = _read_meta(meta_path)
    ranges = _merge_ranges(_meta_ranges(meta), [start, end])
    meta = {
        "size": size,
        "ranges": ranges,
        "updated_at": time.time(),
    }
    _atomic_write_json(meta_path, meta)

    if _is_complete(ranges, size):
        part_path.replace(final_path)
        meta_path.unlink(missing_ok=True)
        return "complete"
    return "partial"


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
    staged = _chunk_staging_path(path, start, end)
    received = 0
    status = "partial"
    try:
        with open(staged, "wb") as f:
            async for chunk in request.stream():
                if not chunk:
                    continue
                if received + len(chunk) > expected:
                    raise HTTPException(400, "upload body exceeded Content-Range")
                hasher.update(chunk)
                f.write(chunk)
                received += len(chunk)

        if received != expected:
            raise HTTPException(400, f"short upload: got {received} of {expected}")
        digest = hasher.hexdigest()
        if x_slipstream_chunk_sha256 and digest != x_slipstream_chunk_sha256:
            raise HTTPException(400, "SHA-256 mismatch")

        async with _upload_lock_for(path):
            status = _commit_verified_chunk(
                staged_path=staged,
                part_path=part,
                meta_path=meta_path,
                final_path=path,
                start=start,
                end=end,
                size=size,
            )
    finally:
        staged.unlink(missing_ok=True)

    return {"status": status, "bytes": received, "sha256": digest}


def run() -> None:
    import uvicorn

    port = int(os.environ.get("PORT", 8770))
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")
