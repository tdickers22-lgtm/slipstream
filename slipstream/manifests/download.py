"""Download manifest: describes per-chunk state for resumable downloads."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from ..constants import MANIFEST_VERSION
from ..errors import DownloadError
from ..models import Lane, RangeChunk, SourceInfo
from ..utils import hash_file_range, open_private_binary, utc_now
from .signing import atomic_write_manifest, verify_manifest_signature


def part_path_for(output: Path) -> Path:
    """Path to the partial output file being assembled at ``output``."""
    return output.with_suffix(output.suffix + ".part")


def manifest_path_for(output: Path) -> Path:
    """Path to the manifest JSON that tracks per-chunk state."""
    part = part_path_for(output)
    return part.with_suffix(part.suffix + ".manifest.json")


def make_manifest(source: SourceInfo, chunk_size: int, chunks: list[RangeChunk]) -> dict:
    """Build a fresh manifest snapshot for a download."""
    return {
        "version": MANIFEST_VERSION,
        "url": source.final_url,
        "size": source.size,
        "etag": source.etag,
        "last_modified": source.last_modified,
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


def manifest_is_compatible(manifest: object, source: SourceInfo) -> bool:
    """True when a stored manifest still matches ``source``.

    URL and size are necessary but not sufficient: a source can replace an
    object with same-sized bytes at the same URL. When HTTP validators are
    available, require them to match so resume cannot splice old completed
    chunks into a new object.
    """
    return isinstance(manifest, dict) and (
        verify_manifest_signature(manifest)
        and manifest.get("version") == MANIFEST_VERSION
        and manifest.get("url") == source.final_url
        and manifest.get("size") == source.size
        and _validators_match(manifest, source)
        and manifest_chunks_are_valid(manifest, source.size)
    )


def manifest_chunks_are_valid(manifest: object, size: int) -> bool:
    """Return whether chunks are one exact, non-overlapping partition."""
    if not isinstance(manifest, dict):
        return False
    raw = manifest.get("chunks")
    if not isinstance(raw, list) or size < 0:
        return False
    if size == 0:
        return raw == []
    if not raw or type(manifest.get("chunk_size")) is not int or manifest["chunk_size"] <= 0:
        return False

    try:
        ordered = sorted(raw, key=lambda item: item["index"])
    except (KeyError, TypeError):
        return False
    next_start = 0
    for expected_index, item in enumerate(ordered):
        if not isinstance(item, dict):
            return False
        index = item.get("index")
        start = item.get("start")
        end = item.get("end")
        if any(type(value) is not int for value in (index, start, end)):
            return False
        if index != expected_index or start != next_start or end < start or end >= size:
            return False
        status = item.get("status")
        if status not in {"pending", "done"}:
            return False
        if status == "done" and manifest.get("operation") != "upload":
            digest = item.get("sha256")
            if (
                not isinstance(digest, str)
                or len(digest) != 64
                or any(ch not in "0123456789abcdef" for ch in digest.lower())
            ):
                return False
        next_start = end + 1
    return next_start == size


def _validators_match(manifest: dict, source: SourceInfo) -> bool:
    """Compare stored HTTP validators against the current source metadata."""
    for field, current in (
        ("etag", source.etag),
        ("last_modified", source.last_modified),
    ):
        stored = manifest.get(field)
        if stored or current:
            if stored != current:
                return False
    return True


def chunks_from_manifest(manifest: dict, only_pending: bool = False) -> list[RangeChunk]:
    """Reconstruct RangeChunk objects from a manifest, sorted by index."""
    size = manifest.get("size")
    if type(size) is not int or not manifest_chunks_are_valid(manifest, size):
        raise DownloadError("manifest chunk layout is invalid")
    chunks: list[RangeChunk] = []
    for item in sorted(manifest.get("chunks", []), key=lambda x: int(x["index"])):
        if only_pending and item.get("status") == "done":
            continue
        chunks.append(
            RangeChunk(
                index=int(item["index"]),
                start=int(item["start"]),
                end=int(item["end"]),
            )
        )
    return chunks


def prepare_resume_state(
    output: Path,
    source: SourceInfo,
    chunk_size: int,
    requested_chunks: list[RangeChunk],
    force: bool,
    resume: bool,
) -> tuple[Path, Path, dict, list[RangeChunk], int, bool]:
    """Load or create the manifest + .part file for a download.

    Returns ``(part_path, manifest_path, manifest, pending_chunks,
    completed_bytes, reused)``. When ``reused`` is True the manifest was
    loaded from disk; previously "done" chunks are re-hashed against the
    partial file to invalidate corrupted ranges.
    """
    tmp = part_path_for(output)
    manifest_path = manifest_path_for(output)

    if force:
        tmp.unlink(missing_ok=True)
        manifest_path.unlink(missing_ok=True)

    manifest: dict | None = None
    reused = False
    if resume and tmp.exists() and manifest_path.exists():
        try:
            candidate = json.loads(manifest_path.read_text())
            if manifest_is_compatible(candidate, source):
                manifest = candidate
                reused = True
        except (json.JSONDecodeError, OSError):
            manifest = None

    if manifest is None:
        manifest = make_manifest(source, chunk_size, requested_chunks)
        with open_private_binary(tmp, "wb") as f:
            f.truncate(source.size)
        atomic_write_manifest(manifest_path, manifest)
    else:
        with open_private_binary(tmp, "r+b") as f:
            f.truncate(source.size)

    completed_bytes = 0
    if reused:
        completed_bytes, invalidated = _revalidate_completed(manifest, tmp)
        if invalidated:
            manifest["updated_at"] = utc_now()
            atomic_write_manifest(manifest_path, manifest)

    pending = chunks_from_manifest(manifest, only_pending=True)
    return tmp, manifest_path, manifest, pending, completed_bytes, reused


def _revalidate_completed(manifest: dict, part_path: Path) -> tuple[int, int]:
    """Verify previously-done chunks still hash correctly. Invalidate if not.

    Returns ``(completed_bytes, invalidated_count)``.
    """
    completed_bytes = 0
    invalidated = 0
    for item in manifest["chunks"]:
        if item.get("status") != "done":
            continue
        expected_sha = item.get("sha256")
        try:
            actual_sha = hash_file_range(part_path, int(item["start"]), int(item["end"]))
        except DownloadError:
            actual_sha = None
        if not expected_sha or actual_sha != expected_sha:
            item["status"] = "pending"
            item.pop("sha256", None)
            item.pop("completed_at", None)
            invalidated += 1
        else:
            completed_bytes += int(item["end"]) - int(item["start"]) + 1
    return completed_bytes, invalidated


async def mark_chunk_done(
    manifest: dict,
    manifest_path: Path,
    manifest_lock: asyncio.Lock,
    chunk: RangeChunk,
    sha256: str,
    lane: Lane,
) -> None:
    """Mark a chunk as completed and persist the manifest atomically."""
    if len(sha256) != 64 or any(ch not in "0123456789abcdef" for ch in sha256.lower()):
        raise DownloadError("completed chunk SHA-256 is invalid")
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
            raise DownloadError(f"chunk {chunk.index} is absent from the manifest")
        manifest["updated_at"] = utc_now()
        atomic_write_manifest(manifest_path, manifest)
