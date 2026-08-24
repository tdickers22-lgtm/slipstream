"""Slipstream-aware upload receiver.

This is a small compatible target for sender-to-receiver Slipstream uploads.
It accepts ordinary whole-file PUTs and chunked Content-Range PUTs, assembling
chunks into files under SLIPSTREAM_RECEIVER_DIR.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from pathlib import Path
from weakref import WeakKeyDictionary

from fastapi import FastAPI, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field

from . import __version__
from .utils import write_file_at

STREAM_CHUNK_SIZE = 64 * 1024
ROOT = Path(os.environ.get("SLIPSTREAM_RECEIVER_DIR", "/tmp/slipstream-receiver")).expanduser()
MAX_FILE_BYTES = int(os.environ.get("SLIPSTREAM_RECEIVER_MAX_FILE_BYTES", str(100 * 1024**3)))
MAX_CHUNK_BYTES = int(os.environ.get("SLIPSTREAM_RECEIVER_MAX_CHUNK_BYTES", str(256 * 1024**2)))
MAX_PROBE_BYTES = int(os.environ.get("SLIPSTREAM_RECEIVER_MAX_PROBE_BYTES", str(4 * 1024**2)))
CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+)$")
_UPLOAD_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[Path, asyncio.Lock]] = (
    WeakKeyDictionary()
)

app = FastAPI(title="Slipstream Receiver", version=__version__, docs_url=None, redoc_url=None)


class UploadSessionRequest(BaseModel):
    """Create or inspect a resumable upload session."""

    path: str = Field(min_length=1, max_length=4096)
    size: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def _require_auth(authorization: str | None) -> None:
    secret = os.environ.get("SLIPSTREAM_RECEIVER_SECRET", "").strip()
    if not secret:
        return
    expected = f"Bearer {secret}"
    if not authorization or not hmac.compare_digest(authorization, expected):
        raise HTTPException(401, "invalid receiver credentials")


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


def _file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as f:
        while data := f.read(1024 * 1024):
            hasher.update(data)
    return hasher.hexdigest()


def _commit_verified_chunk(
    *,
    staged_path: Path,
    part_path: Path,
    meta_path: Path,
    final_path: Path,
    start: int,
    end: int,
    size: int,
    upload_id: str,
    file_sha256: str,
) -> str:
    meta = _read_meta(meta_path)
    if (
        meta.get("upload_id") != upload_id
        or meta.get("size") != size
        or meta.get("sha256") != file_sha256
    ):
        raise HTTPException(409, "upload session is missing or does not match this file")

    if not part_path.exists():
        with open(part_path, "wb") as f:
            f.truncate(size)
        part_path.chmod(0o600)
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
                write_file_at(fd, data, pos)
                pos += len(data)
    finally:
        os.close(fd)

    ranges = _merge_ranges(_meta_ranges(meta), [start, end])
    meta = {
        "upload_id": upload_id,
        "sha256": file_sha256,
        "size": size,
        "ranges": ranges,
        "updated_at": time.time(),
    }
    _atomic_write_json(meta_path, meta)

    if _is_complete(ranges, size):
        actual_sha256 = _file_sha256(part_path)
        if actual_sha256 != file_sha256:
            part_path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            raise HTTPException(409, "assembled upload SHA-256 mismatch; session reset")
        part_path.replace(final_path)
        meta_path.unlink(missing_ok=True)
        return "complete"
    return "partial"


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "upload": {"protocol": "content-range-v1"},
        "limits": {"max_file_bytes": MAX_FILE_BYTES, "max_chunk_bytes": MAX_CHUNK_BYTES},
    }


@app.options("/{name:path}")
async def options(name: str, authorization: str | None = Header(None)):
    _require_auth(authorization)
    _safe_path(name)
    return Response(
        status_code=204,
        headers={
            "Allow": "OPTIONS, PUT",
            "Slipstream-Upload": "content-range-v1",
            "Accept-Put-Ranges": "bytes",
        },
    )


@app.post("/_slipstream/upload-session")
async def upload_session(
    body: UploadSessionRequest,
    authorization: str | None = Header(None),
):
    """Create or inspect authoritative server-side resumable upload state."""
    _require_auth(authorization)
    if body.size > MAX_FILE_BYTES:
        raise HTTPException(413, f"upload exceeds {MAX_FILE_BYTES} byte receiver limit")
    path = _safe_path(body.path.lstrip("/"))
    ROOT.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    meta_path = path.with_name(path.name + ".part.json")

    async with _upload_lock_for(path):
        if path.exists() and path.is_file() and path.stat().st_size == body.size:
            digest = _file_sha256(path)
            if digest == body.sha256:
                part.unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)
                return {
                    "status": "complete",
                    "upload_id": "complete",
                    "size": body.size,
                    "sha256": digest,
                    "ranges": [] if body.size == 0 else [[0, body.size - 1]],
                }

        meta = _read_meta(meta_path)
        compatible = (
            meta.get("size") == body.size
            and meta.get("sha256") == body.sha256
            and isinstance(meta.get("upload_id"), str)
            and bool(meta.get("upload_id"))
            and part.exists()
            and part.stat().st_size == body.size
        )
        if not compatible:
            part.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            if body.size == 0:
                tmp = path.with_name(path.name + f".{time.time_ns()}.tmp")
                tmp.write_bytes(b"")
                tmp.chmod(0o600)
                tmp.replace(path)
                return {
                    "status": "complete",
                    "upload_id": "complete",
                    "size": 0,
                    "sha256": body.sha256,
                    "ranges": [],
                }
            upload_id = secrets.token_urlsafe(32)
            with open(part, "wb") as f:
                f.truncate(body.size)
            part.chmod(0o600)
            meta = {
                "upload_id": upload_id,
                "sha256": body.sha256,
                "size": body.size,
                "ranges": [],
                "updated_at": time.time(),
            }
            _atomic_write_json(meta_path, meta)

        ranges = _meta_ranges(meta)
        # Recover the narrow crash window after metadata was committed but
        # before the completed part was renamed into place.
        if _is_complete(ranges, body.size):
            digest = _file_sha256(part)
            if digest == body.sha256:
                part.replace(path)
                meta_path.unlink(missing_ok=True)
                return {
                    "status": "complete",
                    "upload_id": meta["upload_id"],
                    "size": body.size,
                    "sha256": digest,
                    "ranges": ranges,
                }
            part.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            raise HTTPException(409, "assembled upload SHA-256 mismatch; session reset")

        return {
            "status": "partial",
            "upload_id": meta["upload_id"],
            "size": body.size,
            "sha256": body.sha256,
            "ranges": ranges,
        }


@app.post("/_slipstream/upload-probe")
async def upload_probe(
    request: Request,
    bytes: int = 262144,
    authorization: str | None = Header(None),
):
    """Measure client-to-receiver upload throughput without mutating files."""
    _require_auth(authorization)
    if bytes < 1:
        raise HTTPException(400, "bytes must be >= 1")
    if bytes > MAX_PROBE_BYTES:
        raise HTTPException(413, f"probe exceeds {MAX_PROBE_BYTES} byte receiver limit")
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
    x_slipstream_upload_id: str | None = Header(None),
    x_slipstream_file_sha256: str | None = Header(None),
    authorization: str | None = Header(None),
):
    _require_auth(authorization)
    path = _safe_path(name)
    ROOT.mkdir(parents=True, exist_ok=True)
    hasher = hashlib.sha256()

    if not content_range:
        tmp = path.with_name(
            f"{path.name}.{os.getpid()}.{time.time_ns()}.whole.tmp"
        )
        received = 0
        try:
            with open(tmp, "wb") as f:
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    received += len(chunk)
                    if received > MAX_FILE_BYTES:
                        raise HTTPException(
                            413, f"upload exceeds {MAX_FILE_BYTES} byte receiver limit"
                        )
                    hasher.update(chunk)
                    f.write(chunk)
            tmp.chmod(0o600)
            if x_slipstream_chunk_sha256 and hasher.hexdigest() != x_slipstream_chunk_sha256:
                raise HTTPException(400, "SHA-256 mismatch")
            async with _upload_lock_for(path):
                tmp.replace(path)
                path.with_name(path.name + ".part").unlink(missing_ok=True)
                path.with_name(path.name + ".part.json").unlink(missing_ok=True)
            return {
                "status": "complete",
                "bytes": received,
                "sha256": hasher.hexdigest(),
            }
        finally:
            tmp.unlink(missing_ok=True)

    match = CONTENT_RANGE_RE.match(content_range)
    if not match:
        raise HTTPException(400, "invalid Content-Range")
    start, end, size = map(int, match.groups())
    if end < start or end >= size:
        raise HTTPException(400, "invalid Content-Range bounds")
    expected = end - start + 1
    if size > MAX_FILE_BYTES:
        raise HTTPException(413, f"upload exceeds {MAX_FILE_BYTES} byte receiver limit")
    if expected > MAX_CHUNK_BYTES:
        raise HTTPException(413, f"chunk exceeds {MAX_CHUNK_BYTES} byte receiver limit")
    if not x_slipstream_upload_id or not x_slipstream_file_sha256:
        raise HTTPException(428, "a Slipstream upload session is required")
    if not re.fullmatch(r"[0-9a-f]{64}", x_slipstream_file_sha256):
        raise HTTPException(400, "invalid whole-file SHA-256")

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
        staged.chmod(0o600)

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
                upload_id=x_slipstream_upload_id,
                file_sha256=x_slipstream_file_sha256,
            )
    finally:
        staged.unlink(missing_ok=True)

    return {"status": status, "bytes": received, "sha256": digest}


def run() -> None:
    import uvicorn

    port = int(os.environ.get("PORT", 8770))
    host = os.environ.get("HOST", "127.0.0.1").strip() or "127.0.0.1"
    public_host = host not in {"127.0.0.1", "::1", "localhost"}
    insecure_public = os.environ.get("SLIPSTREAM_INSECURE_PUBLIC", "").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if public_host and not os.environ.get("SLIPSTREAM_RECEIVER_SECRET", "").strip() and not insecure_public:
        raise RuntimeError(
            "refusing to expose an unauthenticated receiver; set "
            "SLIPSTREAM_RECEIVER_SECRET or explicit SLIPSTREAM_INSECURE_PUBLIC=1"
        )
    uvicorn.run(app, host=host, port=port, log_level="info")
