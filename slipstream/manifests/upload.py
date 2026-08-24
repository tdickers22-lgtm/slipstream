"""Upload manifest: describes per-chunk state for resumable uploads."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

from ..constants import MANIFEST_VERSION
from ..errors import UploadError
from ..models import Lane, RangeChunk
from ..utils import utc_now
from .download import chunks_from_manifest, manifest_chunks_are_valid
from .signing import atomic_write_manifest, verify_manifest_signature


def upload_manifest_path_for(file_path: Path, target_url: str) -> Path:
    """Per-target manifest location so two uploads of the same file don't clash."""
    key = hashlib.sha256(target_url.encode("utf-8")).hexdigest()[:12]
    return file_path.with_name(f"{file_path.name}.upload-{key}.manifest.json")


def make_upload_manifest(
    file_path: Path, target_url: str, chunk_size: int, chunks: list[RangeChunk]
) -> dict:
    """Build a fresh manifest snapshot for an upload."""
    stat = file_path.stat()
    manifest = {
        "version": MANIFEST_VERSION,
        "operation": "upload",
        "file": str(file_path),
        "target_url": target_url,
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "chunk_size": chunk_size,
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "chunks": [
            {
                "index": chunk.index,
                "start": chunk.start,
                "end": chunk.end,
                "status": "pending",
            }
            for chunk in chunks
        ],
    }
    if not manifest_chunks_are_valid(manifest, stat.st_size):
        raise UploadError("local file changed while preparing the upload manifest")
    return manifest


def upload_manifest_is_compatible(
    manifest: object, file_path: Path, target_url: str
) -> bool:
    """True when the stored upload manifest still matches file + target."""
    if not isinstance(manifest, dict):
        return False
    try:
        stat = file_path.stat()
    except OSError:
        return False
    return (
        verify_manifest_signature(manifest)
        and manifest.get("version") == MANIFEST_VERSION
        and manifest.get("operation") == "upload"
        and manifest.get("target_url") == target_url
        and manifest.get("size") == stat.st_size
        and manifest.get("mtime_ns") == stat.st_mtime_ns
        and manifest_chunks_are_valid(manifest, stat.st_size)
    )


def reconcile_upload_resume_state(
    manifest: dict,
    manifest_path: Path,
    *,
    upload_id: str,
    file_sha256: str,
    received_ranges: list[list[int]],
) -> tuple[list[RangeChunk], int]:
    """Replace local completion claims with the receiver's authoritative state.

    A local upload manifest is only a cache.  The receiver can legitimately
    lose its partial files between attempts, so no chunk remains ``done``
    unless its complete byte range is present in the current server session.
    """

    def covered(start: int, end: int) -> bool:
        return any(server_start <= start and server_end >= end for server_start, server_end in received_ranges)

    manifest["upload_id"] = upload_id
    manifest["file_sha256"] = file_sha256
    completed_bytes = 0
    for item in manifest["chunks"]:
        start = int(item["start"])
        end = int(item["end"])
        if covered(start, end):
            item["status"] = "done"
            completed_bytes += end - start + 1
        else:
            item["status"] = "pending"
            item.pop("sha256", None)
            item.pop("lane", None)
            item.pop("completed_at", None)
    manifest["updated_at"] = utc_now()
    atomic_write_manifest(manifest_path, manifest)
    return chunks_from_manifest(manifest, only_pending=True), completed_bytes


def prepare_upload_resume_state(
    file_path: Path,
    target_url: str,
    chunk_size: int,
    chunks: list[RangeChunk],
    force: bool,
    resume: bool,
) -> tuple[Path, dict, list[RangeChunk], int, bool]:
    """Load or create an upload manifest. See :func:`prepare_resume_state`."""
    manifest_path = upload_manifest_path_for(file_path, target_url)
    if force:
        manifest_path.unlink(missing_ok=True)

    manifest: dict | None = None
    reused = False
    if resume and manifest_path.exists():
        try:
            candidate = json.loads(manifest_path.read_text())
            if upload_manifest_is_compatible(candidate, file_path, target_url):
                manifest = candidate
                reused = True
        except (json.JSONDecodeError, OSError):
            manifest = None

    if manifest is None:
        manifest = make_upload_manifest(file_path, target_url, chunk_size, chunks)
        atomic_write_manifest(manifest_path, manifest)

    completed_bytes = sum(
        int(item["end"]) - int(item["start"]) + 1
        for item in manifest["chunks"]
        if item.get("status") == "done"
    )
    pending = chunks_from_manifest(manifest, only_pending=True)
    return manifest_path, manifest, pending, completed_bytes, reused


async def mark_upload_chunk_done(
    manifest: dict,
    manifest_path: Path,
    manifest_lock: asyncio.Lock,
    chunk: RangeChunk,
    sha256: str,
    lane: Lane,
) -> None:
    """Mark an upload chunk as done and persist the manifest atomically."""
    if len(sha256) != 64 or any(ch not in "0123456789abcdef" for ch in sha256.lower()):
        raise UploadError("completed upload chunk SHA-256 is invalid")
    async with manifest_lock:
        found = False
        for item in manifest["chunks"]:
            if int(item["index"]) == chunk.index:
                item["status"] = "done"
                item["sha256"] = sha256
                item["lane"] = lane.id
                item["completed_at"] = utc_now()
                found = True
                break
        if not found:
            raise UploadError(f"upload chunk {chunk.index} is absent from the manifest")
        manifest["updated_at"] = utc_now()
        atomic_write_manifest(manifest_path, manifest)
