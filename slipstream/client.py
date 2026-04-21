"""Slipstream client: adaptive direct/helper ranged downloader."""

import argparse
import asyncio
import base64
import hashlib
import json
import math
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx
from tqdm import tqdm

MIB = 1024 * 1024
KIB = 1024
DEFAULT_PROBE_BYTES = 256 * KIB
MAX_UPLOAD_PROBE_BYTES = 4 * MIB
MIN_AUTO_CHUNK = 32 * MIB
MAX_AUTO_CHUNK = 128 * MIB
TARGET_CHUNKS_PER_HELPER = 2
STREAM_CHUNK_SIZE = 64 * KIB
FETCH_TIMEOUT = httpx.Timeout(connect=15.0, read=120.0, write=60.0, pool=15.0)
SMALL_FILE_THRESHOLD = 16 * MIB
DIRECT_BYPASS_FACTOR = 1.15
SLOW_HELPER_KEEP_FACTOR = 0.35
MANIFEST_VERSION = 1


class DownloadError(Exception):
    pass


class UploadError(Exception):
    pass


@dataclass
class SourceInfo:
    final_url: str
    size: int
    supports_ranges: bool
    etag: str | None = None
    last_modified: str | None = None
    cache_control: str | None = None


@dataclass
class DirectProbe:
    ok: bool
    probe_mbps: float = 0.0
    first_byte_ms: float | None = None
    score: float = 0.0
    error: str | None = None


@dataclass
class HelperProbe:
    url: str
    ok: bool
    health_rtt_ms: float | None = None
    fetch_rtt_ms: float | None = None
    origin_rtt_ms: float | None = None
    origin_probe_mbps: float = 0.0
    probe_mbps: float = 0.0
    score: float = 0.0
    error: str | None = None
    region: str | None = None


@dataclass
class RangeChunk:
    index: int
    start: int
    end: int
    attempts: int = 0

    @property
    def size(self) -> int:
        return self.end - self.start + 1


@dataclass
class Lane:
    kind: str
    label: str
    helper_url: str | None = None
    probe_mbps: float = 0.0
    score: float = 0.0
    region: str | None = None
    chunks_done: int = 0
    bytes_done: int = 0
    errors: int = 0
    elapsed_s: float = 0.0
    cache_hits: int = 0

    @property
    def id(self) -> str:
        if self.kind == "direct":
            return "direct"
        return f"helper:{self.helper_url or self.label}"


def safe_filename(url: str) -> str:
    """Derive a filename from a URL, stripped of path traversal components."""
    name = Path(urlparse(url).path).name
    name = name.strip().replace("\x00", "").lstrip(".")
    if not name or "/" in name or os.sep in name:
        return "download"
    return name


def helper_label(url: str) -> str:
    parsed = urlparse(url)
    return parsed.netloc or url


def parse_size(value: str) -> int:
    text = value.strip().lower()
    if not text:
        raise argparse.ArgumentTypeError("size cannot be empty")

    units = {
        "b": 1,
        "k": KIB,
        "kb": KIB,
        "kib": KIB,
        "m": MIB,
        "mb": MIB,
        "mib": MIB,
        "g": 1024 * MIB,
        "gb": 1024 * MIB,
        "gib": 1024 * MIB,
    }
    for suffix, multiplier in sorted(units.items(), key=lambda item: len(item[0]), reverse=True):
        if text.endswith(suffix):
            number = text[: -len(suffix)]
            break
    else:
        number = text
        multiplier = 1

    try:
        size = float(number)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"invalid size: {value!r}") from e
    if size <= 0:
        raise argparse.ArgumentTypeError("size must be positive")
    return max(1, int(size * multiplier))


def choose_chunk_size(
    size: int,
    lane_count: int,
    requested: int | None,
    fastest_probe_mbps: float = 0.0,
) -> int:
    if requested:
        return min(size, requested)

    lanes = max(lane_count, 1)
    if size <= lanes * MAX_AUTO_CHUNK:
        target_chunks = lanes
    elif size <= 1024 * MIB:
        target_chunks = lanes * 2
    elif size <= 4 * 1024 * MIB:
        target_chunks = lanes * 4
    else:
        target_chunks = lanes * TARGET_CHUNKS_PER_HELPER * 4

    raw = math.ceil(size / target_chunks)
    if fastest_probe_mbps > 0:
        # Keep chunks large enough to amortize request setup on fast long-haul
        # lanes, but not so large that a slow lane can create a long tail.
        target_seconds = 4.0 if size >= 1024 * MIB else 2.0
        measured_bytes = int((fastest_probe_mbps * 1e6 / 8) * target_seconds)
        raw = max(raw, measured_bytes)
    chunk_size = min(MAX_AUTO_CHUNK, max(MIN_AUTO_CHUNK, raw))
    chunk_size = math.ceil(chunk_size / MIB) * MIB
    return min(size, chunk_size)


def build_chunks(size: int, chunk_size: int) -> list[RangeChunk]:
    chunks = []
    start = 0
    index = 0
    while start < size:
        end = min(size - 1, start + chunk_size - 1)
        chunks.append(RangeChunk(index=index, start=start, end=end))
        start = end + 1
        index += 1
    return chunks


def helper_score(probe_mbps: float, rtt_ms: float | None, size: int) -> float:
    """Rank helpers with throughput first, but penalize high latency.

    For small objects, the first-byte latency matters more. For large downloads,
    sustained probe throughput dominates the score.
    """
    rtt = rtt_ms if rtt_ms is not None else 1_000.0
    latency_scale = 100.0 if size <= 16 * MIB else 1_000.0
    return probe_mbps / (1.0 + (rtt / latency_scale))


async def resolve_source(
    client: httpx.AsyncClient, url: str
) -> SourceInfo:
    """Follow redirects and return source size/range metadata.

    The range probe is streamed and closed after headers, so a server that
    ignores Range cannot accidentally dump a large body into memory.
    """
    try:
        head = await client.head(url, headers={"Accept-Encoding": "identity"})
        head.raise_for_status()
    except httpx.HTTPError as e:
        raise DownloadError(f"HEAD failed for {url}: {e}") from e

    final_url = str(head.url)
    size = int(head.headers.get("content-length") or 0)
    accept_ranges = head.headers.get("accept-ranges", "").lower()
    supports_ranges = accept_ranges == "bytes"
    etag = head.headers.get("etag")
    last_modified = head.headers.get("last-modified")
    cache_control = head.headers.get("cache-control")

    if size <= 0 or not supports_ranges:
        try:
            async with client.stream(
                "GET",
                final_url,
                headers={"Range": "bytes=0-0", "Accept-Encoding": "identity"},
            ) as probe:
                if probe.status_code == 206:
                    supports_ranges = True
                    cr = probe.headers.get("content-range", "")
                    if "/" in cr:
                        total = cr.rsplit("/", 1)[-1].strip()
                        if total.isdigit():
                            size = int(total)
                elif probe.status_code == 200 and size <= 0:
                    size = int(probe.headers.get("content-length") or 0)
        except httpx.HTTPError as e:
            raise DownloadError(f"range-probe GET failed: {e}") from e

    if size <= 0:
        raise DownloadError("source did not return a usable size")

    if not supports_ranges:
        print(
            "warning: source does not appear to support byte ranges; using direct download only",
            file=sys.stderr,
        )

    return SourceInfo(
        final_url=final_url,
        size=size,
        supports_ranges=supports_ranges,
        etag=etag,
        last_modified=last_modified,
        cache_control=cache_control,
    )


async def probe_direct(
    client: httpx.AsyncClient, source_url: str, size: int, probe_bytes: int
) -> DirectProbe:
    expected = min(size, max(1, probe_bytes))
    headers = {"Range": f"bytes=0-{expected - 1}", "Accept-Encoding": "identity"}
    received = 0
    first_byte_ms: float | None = None
    t0 = time.perf_counter()

    try:
        async with client.stream(
            "GET", source_url, headers=headers, timeout=FETCH_TIMEOUT
        ) as r:
            if r.status_code != 206:
                return DirectProbe(ok=False, error=f"range probe returned HTTP {r.status_code}")
            async for chunk in r.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE):
                if first_byte_ms is None:
                    first_byte_ms = (time.perf_counter() - t0) * 1000
                received += len(chunk)
                if received > expected:
                    return DirectProbe(
                        ok=False,
                        first_byte_ms=first_byte_ms,
                        error=f"range probe read more than {expected} bytes",
                    )
    except httpx.HTTPError as e:
        return DirectProbe(ok=False, first_byte_ms=first_byte_ms, error=str(e))

    elapsed = time.perf_counter() - t0
    if received != expected:
        return DirectProbe(
            ok=False,
            first_byte_ms=first_byte_ms,
            error=f"range probe short read: got {received} of {expected}",
        )
    probe_mbps = received * 8 / elapsed / 1e6 if elapsed > 0 else 0.0
    return DirectProbe(
        ok=True,
        probe_mbps=probe_mbps,
        first_byte_ms=first_byte_ms,
        score=helper_score(probe_mbps, first_byte_ms, size),
    )


async def probe_helper(
    client: httpx.AsyncClient,
    helper: str,
    source_url: str,
    size: int,
    secret: str,
    probe_bytes: int,
) -> HelperProbe:
    headers = {"Authorization": f"Bearer {secret}"} if secret else {}
    health_rtt_ms: float | None = None
    region: str | None = None

    try:
        t0 = time.perf_counter()
        r = await client.get(f"{helper.rstrip('/')}/health", timeout=10.0)
        r.raise_for_status()
        health_rtt_ms = (time.perf_counter() - t0) * 1000
        try:
            region = r.json().get("region") or None
        except ValueError:
            region = None
    except httpx.HTTPError as e:
        return HelperProbe(url=helper, ok=False, error=f"health failed: {e}")

    if probe_bytes <= 0:
        score = helper_score(1.0, health_rtt_ms, size)
        return HelperProbe(
            url=helper,
            ok=True,
            health_rtt_ms=health_rtt_ms,
            score=score,
            region=region,
        )

    expected = min(size, probe_bytes)
    origin_rtt_ms: float | None = None
    origin_probe_mbps = 0.0

    try:
        r = await client.get(
            f"{helper.rstrip('/')}/probe",
            params={"url": source_url, "bytes": expected},
            headers=headers,
            timeout=FETCH_TIMEOUT,
        )
        if r.status_code not in (404, 405):
            r.raise_for_status()
            data = r.json()
            received = int(data.get("bytes") or 0)
            if received != expected:
                return HelperProbe(
                    url=helper,
                    ok=False,
                    health_rtt_ms=health_rtt_ms,
                    error=f"helper probe short read: got {received} of {expected}",
                    region=region,
                )
            origin_probe_mbps = float(data.get("throughput_mbps") or 0.0)
            origin_rtt_ms = float(data.get("first_byte_ms") or 0.0)
            region = data.get("region") or region
    except (httpx.HTTPError, ValueError):
        # Older helpers do not expose /probe. The full relay probe below is
        # enough to rank them, just without origin-side breakdown.
        pass

    params = {"url": source_url, "start": 0, "end": expected - 1}
    received = 0
    fetch_rtt_ms: float | None = None
    t0 = time.perf_counter()

    try:
        async with client.stream(
            "GET",
            f"{helper.rstrip('/')}/fetch",
            params=params,
            headers=headers,
            timeout=FETCH_TIMEOUT,
        ) as r:
            r.raise_for_status()
            fetch_rtt_ms = (time.perf_counter() - t0) * 1000
            async for chunk in r.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE):
                received += len(chunk)

        if received != expected:
            return HelperProbe(
                url=helper,
                ok=False,
                health_rtt_ms=health_rtt_ms,
                fetch_rtt_ms=fetch_rtt_ms,
                error=f"probe short read: got {received} of {expected}",
                region=region,
            )
    except httpx.HTTPError as e:
        return HelperProbe(
            url=helper,
            ok=False,
            health_rtt_ms=health_rtt_ms,
            fetch_rtt_ms=fetch_rtt_ms,
            error=f"fetch probe failed: {e}",
            region=region,
        )

    elapsed = time.perf_counter() - t0
    probe_mbps = received * 8 / elapsed / 1e6 if elapsed > 0 else 0.0
    scored_rtt_ms = (
        (health_rtt_ms or 0.0) + origin_rtt_ms
        if origin_rtt_ms is not None
        else fetch_rtt_ms or health_rtt_ms
    )
    score = helper_score(probe_mbps, scored_rtt_ms, size)
    return HelperProbe(
        url=helper,
        ok=True,
        health_rtt_ms=health_rtt_ms,
        fetch_rtt_ms=fetch_rtt_ms,
        origin_rtt_ms=origin_rtt_ms,
        origin_probe_mbps=origin_probe_mbps,
        probe_mbps=probe_mbps,
        score=score,
        region=region,
    )


async def select_helpers(
    client: httpx.AsyncClient,
    helpers: list[str],
    source_url: str,
    size: int,
    secret: str,
    max_helpers: int,
    probe_bytes: int,
    skip_probe: bool,
    force_probe: bool,
) -> list[HelperProbe]:
    selected_count = max_helpers if max_helpers > 0 else len(helpers)
    selected_count = min(selected_count, len(helpers))
    probe_needed = force_probe or selected_count < len(helpers)

    if skip_probe or not probe_needed:
        selected = helpers[: max_helpers or None]
        if not skip_probe and not probe_needed:
            print(
                f"using all {len(selected)} helper{'s' if len(selected) != 1 else ''}; "
                "skipping destination probe"
            )
        return [HelperProbe(url=helper, ok=True, score=0.0) for helper in selected]

    print(f"probing {len(helpers)} helper{'s' if len(helpers) != 1 else ''} against destination")
    probes = await asyncio.gather(
        *[
            probe_helper(client, helper, source_url, size, secret, probe_bytes)
            for helper in helpers
        ]
    )
    ok = [probe for probe in probes if probe.ok]
    ok.sort(key=lambda probe: probe.score, reverse=True)

    if max_helpers > 0:
        ok = ok[:max_helpers]

    if ok:
        print("selected helpers:")
        for probe in ok:
            parts = [helper_label(probe.url)]
            if probe.region:
                parts.append(f"region {probe.region}")
            if probe.probe_mbps:
                parts.append(f"{probe.probe_mbps:.1f} Mbps relay probe")
            if probe.origin_probe_mbps:
                parts.append(f"{probe.origin_probe_mbps:.1f} Mbps origin probe")
            if probe.fetch_rtt_ms is not None:
                parts.append(f"{probe.fetch_rtt_ms:.0f} ms relay TTFB")
            if probe.origin_rtt_ms is not None:
                parts.append(f"{probe.origin_rtt_ms:.0f} ms origin TTFB")
            elif probe.health_rtt_ms is not None:
                parts.append(f"{probe.health_rtt_ms:.0f} ms health RTT")
            print(f"  - {'; '.join(parts)}")
        return ok

    print("helper probe failures:", file=sys.stderr)
    for probe in probes:
        print(f"  - {helper_label(probe.url)}: {probe.error or 'unknown error'}", file=sys.stderr)
    return []


def helper_probe_to_lane(probe: HelperProbe) -> Lane:
    return Lane(
        kind="helper",
        label=helper_label(probe.url),
        helper_url=probe.url,
        probe_mbps=probe.probe_mbps,
        score=probe.score,
        region=probe.region,
    )


def choose_lanes(
    mode: str,
    source_size: int,
    direct_probe: DirectProbe | None,
    helper_probes: list[HelperProbe],
) -> tuple[list[Lane], str]:
    direct_lane = None
    if direct_probe and direct_probe.ok:
        direct_lane = Lane(
            kind="direct",
            label="direct",
            probe_mbps=direct_probe.probe_mbps,
            score=direct_probe.score,
        )
    helper_lanes = [helper_probe_to_lane(probe) for probe in helper_probes if probe.ok]

    if mode == "direct":
        return ([direct_lane] if direct_lane else []), "direct mode"
    if mode == "helpers":
        return helper_lanes, "helpers mode"
    if mode == "hybrid":
        lanes = ([direct_lane] if direct_lane else []) + helper_lanes
        return lanes, "hybrid mode"

    if not direct_lane:
        return helper_lanes, "direct path unavailable"
    if not helper_lanes:
        return [direct_lane], "no usable helpers"

    measured_helpers = [lane for lane in helper_lanes if lane.probe_mbps > 0]
    if not measured_helpers:
        return [direct_lane, *helper_lanes], "helpers were not measured"

    best_helper = max(measured_helpers, key=lambda lane: lane.score)
    if source_size <= SMALL_FILE_THRESHOLD and direct_lane.score >= best_helper.score * DIRECT_BYPASS_FACTOR:
        return [direct_lane], "small file: direct path measured fastest"

    if (
        direct_lane.probe_mbps > 0
        and best_helper.probe_mbps < direct_lane.probe_mbps / DIRECT_BYPASS_FACTOR
    ):
        return [direct_lane], "direct path measured faster than every helper"

    floor = max(best_helper.probe_mbps * SLOW_HELPER_KEEP_FACTOR, 1.0)
    kept_helpers = [
        lane for lane in helper_lanes if lane.probe_mbps == 0 or lane.probe_mbps >= floor
    ]
    lanes = [direct_lane, *kept_helpers]
    return lanes, "adaptive hybrid"


async def fetch_range_once(
    client: httpx.AsyncClient,
    lane: Lane,
    source_url: str,
    start: int,
    end: int,
    fd: int,
    secret: str,
    progress: tqdm,
) -> tuple[str, bool]:
    """Fetch one byte-range through a lane, writing to fd at the correct offset."""
    expected = end - start + 1
    if lane.kind == "helper":
        if not lane.helper_url:
            raise DownloadError("helper lane has no helper URL")
        headers = {"Authorization": f"Bearer {secret}"} if secret else {}
        request_url = f"{lane.helper_url.rstrip('/')}/fetch"
        params = {"url": source_url, "start": start, "end": end}
        require_partial = False
    else:
        headers = {"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"}
        request_url = source_url
        params = None
        require_partial = True

    received = 0
    pos = start
    hasher = hashlib.sha256()
    cache_hit = False
    try:
        async with client.stream(
            "GET",
            request_url,
            params=params,
            headers=headers,
            timeout=FETCH_TIMEOUT,
        ) as r:
            r.raise_for_status()
            if require_partial and r.status_code != 206:
                raise DownloadError(f"direct range returned HTTP {r.status_code}")
            cache_hit = r.headers.get("x-slipstream-cache", "").upper() == "HIT"
            async for data in r.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE):
                if received + len(data) > expected:
                    raise DownloadError(
                        f"long read from {lane.label}: got more than {expected} bytes"
                    )
                os.pwrite(fd, data, pos)
                hasher.update(data)
                pos += len(data)
                received += len(data)
                progress.update(len(data))

        if received != expected:
            raise DownloadError(
                f"short read from {lane.label}: got {received} of {expected} bytes"
            )
    except (httpx.HTTPError, DownloadError, OSError):
        if received:
            progress.update(-received)
        raise
    return hasher.hexdigest(), cache_hit


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def part_path_for(output: Path) -> Path:
    return output.with_suffix(output.suffix + ".part")


def manifest_path_for(output: Path) -> Path:
    return part_path_for(output).with_suffix(part_path_for(output).suffix + ".manifest.json")


def make_manifest(source: SourceInfo, chunk_size: int, chunks: list[RangeChunk]) -> dict:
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


def atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    tmp.replace(path)


def hash_file_range(path: Path, start: int, end: int) -> str:
    hasher = hashlib.sha256()
    remaining = end - start + 1
    with open(path, "rb") as f:
        f.seek(start)
        while remaining > 0:
            data = f.read(min(remaining, 1024 * 1024))
            if not data:
                break
            hasher.update(data)
            remaining -= len(data)
    if remaining:
        raise DownloadError(f"could not read completed range {start}-{end}")
    return hasher.hexdigest()


def manifest_is_compatible(manifest: dict, source: SourceInfo) -> bool:
    return (
        manifest.get("version") == MANIFEST_VERSION
        and manifest.get("url") == source.final_url
        and manifest.get("size") == source.size
        and isinstance(manifest.get("chunks"), list)
    )


def chunks_from_manifest(manifest: dict, only_pending: bool = False) -> list[RangeChunk]:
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
        with open(tmp, "wb") as f:
            f.truncate(source.size)
        atomic_write_json(manifest_path, manifest)
    else:
        with open(tmp, "r+b") as f:
            f.truncate(source.size)

    completed_bytes = 0
    if reused:
        invalidated = 0
        for item in manifest["chunks"]:
            if item.get("status") != "done":
                continue
            expected_sha = item.get("sha256")
            try:
                actual_sha = hash_file_range(tmp, int(item["start"]), int(item["end"]))
            except DownloadError:
                actual_sha = None
            if not expected_sha or actual_sha != expected_sha:
                item["status"] = "pending"
                item.pop("sha256", None)
                item.pop("completed_at", None)
                invalidated += 1
            else:
                completed_bytes += int(item["end"]) - int(item["start"]) + 1
        if invalidated:
            manifest["updated_at"] = utc_now()
            atomic_write_json(manifest_path, manifest)
    else:
        completed_bytes = 0

    pending = chunks_from_manifest(manifest, only_pending=True)
    return tmp, manifest_path, manifest, pending, completed_bytes, reused


async def mark_chunk_done(
    manifest: dict,
    manifest_path: Path,
    manifest_lock: asyncio.Lock,
    chunk: RangeChunk,
    sha256: str,
    lane: Lane,
) -> None:
    async with manifest_lock:
        for item in manifest["chunks"]:
            if int(item["index"]) == chunk.index:
                item["status"] = "done"
                item["sha256"] = sha256
                item["lane"] = lane.id
                item["completed_at"] = utc_now()
                break
        manifest["updated_at"] = utc_now()
        atomic_write_json(manifest_path, manifest)


async def worker(
    client: httpx.AsyncClient,
    lane: Lane,
    source_url: str,
    fd: int,
    secret: str,
    progress: tqdm,
    queue: asyncio.Queue[RangeChunk],
    stop_event: asyncio.Event,
    warnings: list[str],
    fatal_errors: list[str],
    max_chunk_attempts: int,
    manifest: dict,
    manifest_path: Path,
    manifest_lock: asyncio.Lock,
) -> None:
    consecutive_failures = 0

    while not stop_event.is_set():
        try:
            chunk = await asyncio.wait_for(queue.get(), timeout=0.2)
        except asyncio.TimeoutError:
            continue

        try:
            chunk.attempts += 1
            t0 = time.perf_counter()
            sha256, cache_hit = await fetch_range_once(
                client,
                lane,
                source_url,
                chunk.start,
                chunk.end,
                fd,
                secret,
                progress,
            )
            elapsed = time.perf_counter() - t0
            lane.chunks_done += 1
            lane.bytes_done += chunk.size
            lane.elapsed_s += elapsed
            if cache_hit:
                lane.cache_hits += 1
            await mark_chunk_done(manifest, manifest_path, manifest_lock, chunk, sha256, lane)
            consecutive_failures = 0
        except (httpx.HTTPError, DownloadError, OSError) as e:
            lane.errors += 1
            consecutive_failures += 1
            if chunk.attempts >= max_chunk_attempts:
                fatal_errors.append(
                    f"chunk {chunk.index} [{chunk.start}-{chunk.end}] failed "
                    f"after {chunk.attempts} attempts; last lane {lane.label}: {e}"
                )
                stop_event.set()
            else:
                warnings.append(
                    f"{lane.label} failed chunk {chunk.index} attempt "
                    f"{chunk.attempts}: {e}"
                )
                await asyncio.sleep(min(2.0, 0.25 * (2 ** min(chunk.attempts, 3))))
                await queue.put(chunk)

            if consecutive_failures >= 2:
                warnings.append(f"{lane.label} removed after repeated failures")
                return
        finally:
            queue.task_done()


async def run_chunk_queue(
    client: httpx.AsyncClient,
    lanes: list[Lane],
    source_url: str,
    fd: int,
    secret: str,
    progress: tqdm,
    chunks: list[RangeChunk],
    max_chunk_attempts: int,
    manifest: dict,
    manifest_path: Path,
) -> tuple[list[str], list[str]]:
    queue: asyncio.Queue[RangeChunk] = asyncio.Queue()
    for chunk in chunks:
        queue.put_nowait(chunk)

    stop_event = asyncio.Event()
    warnings: list[str] = []
    fatal_errors: list[str] = []
    manifest_lock = asyncio.Lock()
    tasks = [
        asyncio.create_task(
            worker(
                client,
                lane,
                source_url,
                fd,
                secret,
                progress,
                queue,
                stop_event,
                warnings,
                fatal_errors,
                max_chunk_attempts,
                manifest,
                manifest_path,
                manifest_lock,
            )
        )
        for lane in lanes
    ]
    join_task = asyncio.create_task(queue.join())

    try:
        while not join_task.done():
            if stop_event.is_set():
                break
            if all(task.done() for task in tasks):
                fatal_errors.append("all lanes stopped before the queue drained")
                stop_event.set()
                break
            await asyncio.sleep(0.1)

        if not stop_event.is_set():
            await join_task
    finally:
        stop_event.set()
        if not join_task.done():
            join_task.cancel()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    return fatal_errors, warnings


async def download_direct_whole(
    client: httpx.AsyncClient,
    source: SourceInfo,
    output: Path,
    force: bool,
) -> int:
    tmp = part_path_for(output)
    if force:
        tmp.unlink(missing_ok=True)
        manifest_path_for(output).unlink(missing_ok=True)

    received = 0
    try:
        with open(tmp, "wb") as f:
            with tqdm(total=source.size, unit="B", unit_scale=True, unit_divisor=1024) as progress:
                async with client.stream(
                    "GET",
                    source.final_url,
                    headers={"Accept-Encoding": "identity"},
                    timeout=FETCH_TIMEOUT,
                ) as r:
                    r.raise_for_status()
                    if "content-length" in r.headers:
                        try:
                            response_size = int(r.headers["content-length"])
                        except ValueError:
                            response_size = source.size
                        if response_size != source.size:
                            raise DownloadError(
                                f"direct response size changed: expected {source.size}, got {response_size}"
                            )
                    async for data in r.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE):
                        f.write(data)
                        received += len(data)
                        progress.update(len(data))
        if received != source.size:
            raise DownloadError(f"short direct download: got {received} of {source.size} bytes")
    except (httpx.HTTPError, DownloadError, OSError) as e:
        print(f"\nerror: direct download failed: {e}", file=sys.stderr)
        tmp.unlink(missing_ok=True)
        return 1

    tmp.replace(output)
    print(f"done: {output} ({source.size} bytes, direct)")
    return 0


async def download(
    url: str,
    output: Path,
    coordinator: str,
    secret: str,
    force: bool,
    mode: str,
    resume: bool,
    max_helpers: int,
    chunk_size: int | None,
    probe_bytes: int,
    skip_probe: bool,
    force_probe: bool,
    max_chunk_attempts: int,
) -> int:
    if output.exists() and not force:
        print(
            f"error: {output} already exists; pass --force to overwrite",
            file=sys.stderr,
        )
        return 2

    limits = httpx.Limits(max_connections=200, max_keepalive_connections=100)
    async with httpx.AsyncClient(
        limits=limits, follow_redirects=True, timeout=30.0
    ) as probe:
        try:
            source = await resolve_source(probe, url)
        except DownloadError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2

        if not source.supports_ranges:
            if mode == "helpers":
                print("error: helpers mode requires a range-supporting source", file=sys.stderr)
                return 2
            print(f"downloading {source.size / 1e6:.1f} MB via direct path")
            return await download_direct_whole(probe, source, output, force)

        direct_probe: DirectProbe | None = None
        if mode != "helpers":
            direct_probe = await probe_direct(probe, source.final_url, source.size, probe_bytes)
            if direct_probe.ok:
                print(
                    "direct lane: "
                    f"{direct_probe.probe_mbps:.1f} Mbps probe"
                    + (
                        f"; {direct_probe.first_byte_ms:.0f} ms first byte"
                        if direct_probe.first_byte_ms is not None
                        else ""
                    )
                )
            else:
                print(
                    f"warning: direct range probe failed: {direct_probe.error}",
                    file=sys.stderr,
                )

        selected: list[HelperProbe] = []
        if mode != "direct":
            try:
                r = await probe.get(
                    f"{coordinator.rstrip('/')}/helpers",
                    params={"destination": source.final_url},
                )
                r.raise_for_status()
                helpers = r.json().get("helpers", [])
                if not isinstance(helpers, list):
                    raise ValueError("coordinator response did not include a helper list")
            except (httpx.HTTPError, ValueError) as e:
                if mode == "helpers":
                    print(f"error: coordinator query failed: {e}", file=sys.stderr)
                    return 2
                print(f"warning: coordinator unavailable; using direct only: {e}", file=sys.stderr)
                helpers = []

            if helpers:
                selected = await select_helpers(
                    probe,
                    helpers,
                    source.final_url,
                    source.size,
                    secret,
                    max_helpers,
                    probe_bytes,
                    skip_probe,
                    force_probe or mode == "auto",
                )
            elif mode == "helpers":
                print("error: coordinator returned no helpers", file=sys.stderr)
                return 2

        lanes, lane_reason = choose_lanes(mode, source.size, direct_probe, selected)
        if not lanes:
            print("error: no usable download lane", file=sys.stderr)
            return 2

        fastest_probe = max((lane.probe_mbps for lane in lanes), default=0.0)
        actual_chunk_size = choose_chunk_size(source.size, len(lanes), chunk_size, fastest_probe)
        chunks = build_chunks(source.size, actual_chunk_size)
        tmp, manifest_path, manifest, pending_chunks, completed_bytes, resumed = prepare_resume_state(
            output,
            source,
            actual_chunk_size,
            chunks,
            force,
            resume,
        )
        if not pending_chunks:
            tmp.replace(output)
            manifest_path.unlink(missing_ok=True)
            print(f"done: {output} ({source.size} bytes, resumed from complete manifest)")
            return 0

        mb = source.size / 1e6
        chunk_mb = actual_chunk_size / 1e6
        lane_labels = ", ".join(lane.label for lane in lanes)
        print(
            f"downloading {mb:.1f} MB via {lane_labels} ({lane_reason}) "
            f"using {len(pending_chunks)} pending / {len(manifest['chunks'])} total chunk"
            f"{'s' if len(manifest['chunks']) != 1 else ''} "
            f"of up to {chunk_mb:.1f} MB"
        )
        if resumed and completed_bytes:
            print(f"resuming verified partial download: {completed_bytes / 1e6:.1f} MB already done")

        fd = os.open(tmp, os.O_WRONLY)
        try:
            with tqdm(
                total=source.size,
                initial=completed_bytes,
                unit="B",
                unit_scale=True,
                unit_divisor=1024,
            ) as progress:
                fatal_errors, warnings = await run_chunk_queue(
                    probe,
                    lanes,
                    source.final_url,
                    fd,
                    secret,
                    progress,
                    pending_chunks,
                    max_chunk_attempts,
                    manifest,
                    manifest_path,
                )
                if fatal_errors:
                    print("\nerror: download did not complete", file=sys.stderr)
                    for err in fatal_errors[-8:]:
                        print(f"  - {err}", file=sys.stderr)
                    os.close(fd)
                    print(f"partial state kept for resume: {tmp}", file=sys.stderr)
                    return 1
                if warnings:
                    print(f"completed with {len(warnings)} recovered lane error(s)")
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

        tmp.replace(output)
        manifest_path.unlink(missing_ok=True)
        for lane in lanes:
            if lane.bytes_done:
                mbps = lane.bytes_done * 8 / lane.elapsed_s / 1e6 if lane.elapsed_s > 0 else 0.0
                cache_note = f", {lane.cache_hits} cache hit(s)" if lane.cache_hits else ""
                print(
                    f"lane {lane.label}: {lane.chunks_done} chunk(s), "
                    f"{lane.bytes_done / 1e6:.1f} MB, {mbps:.1f} Mbps{cache_note}"
                )
        print(f"done: {output} ({source.size} bytes)")
        return 0


def parse_headers(values: list[str] | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    for raw in values or []:
        if ":" not in raw:
            raise argparse.ArgumentTypeError(f"invalid header {raw!r}; expected 'Name: value'")
        name, value = raw.split(":", 1)
        name = name.strip()
        if not name:
            raise argparse.ArgumentTypeError("header name cannot be empty")
        if name.lower() in {"host", "content-length", "content-range", "transfer-encoding"}:
            raise argparse.ArgumentTypeError(f"header {name!r} is managed by Slipstream")
        headers[name] = value.strip()
    return headers


def encode_header_values(values: list[str]) -> str:
    payload = json.dumps(values, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii")


async def probe_upload_target(
    client: httpx.AsyncClient, target_url: str, headers: dict[str, str]
) -> bool:
    try:
        r = await client.options(target_url, headers=headers)
    except httpx.HTTPError:
        return False
    support = " ".join(
        [
            r.headers.get("slipstream-upload", ""),
            r.headers.get("accept-put-ranges", ""),
            r.headers.get("accept-ranges", ""),
            r.headers.get("allow", ""),
        ]
    ).lower()
    return "content-range" in support or "bytes" in support


async def iter_file_range(path: Path, start: int, end: int, progress: tqdm):
    remaining = end - start + 1
    with open(path, "rb") as f:
        f.seek(start)
        while remaining > 0:
            data = f.read(min(STREAM_CHUNK_SIZE, remaining))
            if not data:
                break
            remaining -= len(data)
            progress.update(len(data))
            yield data
            await asyncio.sleep(0)
    if remaining:
        raise UploadError(f"could not read upload range {start}-{end}")


def upload_manifest_path_for(file_path: Path, target_url: str) -> Path:
    key = hashlib.sha256(target_url.encode("utf-8")).hexdigest()[:12]
    return file_path.with_name(f"{file_path.name}.upload-{key}.manifest.json")


def make_upload_manifest(file_path: Path, target_url: str, chunk_size: int, chunks: list[RangeChunk]) -> dict:
    stat = file_path.stat()
    return {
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


def upload_manifest_is_compatible(manifest: dict, file_path: Path, target_url: str) -> bool:
    try:
        stat = file_path.stat()
    except OSError:
        return False
    return (
        manifest.get("version") == MANIFEST_VERSION
        and manifest.get("operation") == "upload"
        and manifest.get("target_url") == target_url
        and manifest.get("size") == stat.st_size
        and manifest.get("mtime_ns") == stat.st_mtime_ns
        and isinstance(manifest.get("chunks"), list)
    )


def prepare_upload_resume_state(
    file_path: Path,
    target_url: str,
    chunk_size: int,
    chunks: list[RangeChunk],
    force: bool,
    resume: bool,
) -> tuple[Path, dict, list[RangeChunk], int, bool]:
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
        atomic_write_json(manifest_path, manifest)

    completed_bytes = 0
    for item in manifest["chunks"]:
        if item.get("status") == "done":
            completed_bytes += int(item["end"]) - int(item["start"]) + 1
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
    async with manifest_lock:
        for item in manifest["chunks"]:
            if int(item["index"]) == chunk.index:
                item["status"] = "done"
                item["sha256"] = sha256
                item["lane"] = lane.id
                item["completed_at"] = utc_now()
                break
        manifest["updated_at"] = utc_now()
        atomic_write_json(manifest_path, manifest)


async def upload_single_put(
    client: httpx.AsyncClient,
    file_path: Path,
    target_url: str,
    headers: dict[str, str],
    content_type: str,
) -> int:
    size = file_path.stat().st_size
    put_headers = {
        **headers,
        "Content-Type": content_type,
        "Content-Length": str(size),
    }
    sent = 0
    progress: tqdm | None = None
    try:
        with tqdm(total=size, unit="B", unit_scale=True, unit_divisor=1024) as progress_bar:
            progress = progress_bar
            async def body():
                nonlocal sent
                with open(file_path, "rb") as f:
                    while True:
                        data = f.read(STREAM_CHUNK_SIZE)
                        if not data:
                            break
                        sent += len(data)
                        progress_bar.update(len(data))
                        yield data
                        await asyncio.sleep(0)

            r = await client.put(target_url, headers=put_headers, content=body(), timeout=FETCH_TIMEOUT)
            if r.status_code < 200 or r.status_code >= 300:
                raise UploadError(f"target returned HTTP {r.status_code}: {r.text[:512]}")
    except (httpx.HTTPError, UploadError, OSError) as e:
        if sent and progress is not None:
            progress.update(-sent)
        print(f"\nerror: direct upload failed: {e}", file=sys.stderr)
        return 1
    print(f"uploaded: {file_path} -> {target_url} ({size} bytes, direct single PUT)")
    return 0


async def probe_upload_helper(
    client: httpx.AsyncClient,
    helper: str,
    secret: str,
    probe_bytes: int,
) -> HelperProbe:
    headers = {"Authorization": f"Bearer {secret}"} if secret else {}
    health_rtt_ms: float | None = None
    region: str | None = None
    try:
        t0 = time.perf_counter()
        r = await client.get(f"{helper.rstrip('/')}/health", timeout=10.0)
        r.raise_for_status()
        health_rtt_ms = (time.perf_counter() - t0) * 1000
        data = r.json()
        region = data.get("region") or None
        if not data.get("upload", {}).get("content_range_relay"):
            return HelperProbe(url=helper, ok=False, error="helper does not advertise upload relay")
    except (httpx.HTTPError, ValueError) as e:
        return HelperProbe(url=helper, ok=False, error=f"health failed: {e}")

    expected = min(MAX_UPLOAD_PROBE_BYTES, max(1, probe_bytes))
    body = b"\0" * expected
    t0 = time.perf_counter()
    try:
        r = await client.post(
            f"{helper.rstrip('/')}/upload-probe",
            params={"bytes": expected},
            headers=headers,
            content=body,
            timeout=FETCH_TIMEOUT,
        )
        r.raise_for_status()
        data = r.json()
        received = int(data.get("bytes") or 0)
        if received != expected:
            return HelperProbe(
                url=helper,
                ok=False,
                health_rtt_ms=health_rtt_ms,
                error=f"upload probe short read: got {received} of {expected}",
                region=region,
            )
        probe_mbps = float(data.get("throughput_mbps") or 0.0)
        region = data.get("region") or region
    except (httpx.HTTPError, ValueError) as e:
        return HelperProbe(
            url=helper,
            ok=False,
            health_rtt_ms=health_rtt_ms,
            error=f"upload probe failed: {e}",
            region=region,
        )

    elapsed = time.perf_counter() - t0
    if probe_mbps <= 0:
        probe_mbps = expected * 8 / elapsed / 1e6 if elapsed > 0 else 0.0
    return HelperProbe(
        url=helper,
        ok=True,
        health_rtt_ms=health_rtt_ms,
        probe_mbps=probe_mbps,
        score=helper_score(probe_mbps, health_rtt_ms, expected),
        region=region,
    )


async def select_upload_helpers(
    client: httpx.AsyncClient,
    helpers: list[str],
    secret: str,
    max_helpers: int,
    probe_bytes: int,
) -> list[HelperProbe]:
    print(f"probing {len(helpers)} helper{'s' if len(helpers) != 1 else ''} for upload relay")
    probes = await asyncio.gather(
        *[probe_upload_helper(client, helper, secret, probe_bytes) for helper in helpers]
    )
    ok = [probe for probe in probes if probe.ok]
    ok.sort(key=lambda probe: probe.score, reverse=True)
    if max_helpers > 0:
        ok = ok[:max_helpers]
    if ok:
        print("selected upload helpers:")
        for probe in ok:
            parts = [helper_label(probe.url)]
            if probe.region:
                parts.append(f"region {probe.region}")
            if probe.probe_mbps:
                parts.append(f"{probe.probe_mbps:.1f} Mbps client-to-helper probe")
            if probe.health_rtt_ms is not None:
                parts.append(f"{probe.health_rtt_ms:.0f} ms health RTT")
            print(f"  - {'; '.join(parts)}")
        return ok
    print("upload helper probe failures:", file=sys.stderr)
    for probe in probes:
        print(f"  - {helper_label(probe.url)}: {probe.error or 'unknown error'}", file=sys.stderr)
    return []


def choose_upload_lanes(mode: str, size: int, helper_probes: list[HelperProbe]) -> tuple[list[Lane], str]:
    direct_lane = Lane(kind="direct", label="direct")
    helper_lanes = [helper_probe_to_lane(probe) for probe in helper_probes if probe.ok]
    if mode == "direct":
        return [direct_lane], "direct mode"
    if mode == "helpers":
        return helper_lanes, "helpers mode"
    if mode == "hybrid":
        return [direct_lane, *helper_lanes], "hybrid mode"
    if size <= SMALL_FILE_THRESHOLD or not helper_lanes:
        return [direct_lane], "small file or no usable helpers"
    return [direct_lane, *helper_lanes], "adaptive hybrid upload"


async def upload_chunk_once(
    client: httpx.AsyncClient,
    lane: Lane,
    file_path: Path,
    target_url: str,
    file_size: int,
    chunk: RangeChunk,
    target_headers: dict[str, str],
    target_header_values: list[str],
    content_type: str,
    secret: str,
    progress: tqdm,
) -> str:
    expected = chunk.size
    sha256 = hash_file_range(file_path, chunk.start, chunk.end)
    sent = 0

    async def body():
        nonlocal sent
        remaining = expected
        with open(file_path, "rb") as f:
            f.seek(chunk.start)
            while remaining > 0:
                data = f.read(min(STREAM_CHUNK_SIZE, remaining))
                if not data:
                    break
                remaining -= len(data)
                sent += len(data)
                progress.update(len(data))
                yield data
                await asyncio.sleep(0)
        if remaining:
            raise UploadError(f"could not read upload range {chunk.start}-{chunk.end}")

    if lane.kind == "helper":
        if not lane.helper_url:
            raise UploadError("helper lane has no helper URL")
        request_url = f"{lane.helper_url.rstrip('/')}/upload"
        params: list[tuple[str, str]] = [
            ("url", target_url),
            ("start", str(chunk.start)),
            ("end", str(chunk.end)),
            ("size", str(file_size)),
            ("sha256", sha256),
            ("content_type", content_type),
        ]
        headers = {"Authorization": f"Bearer {secret}"} if secret else {}
        if target_header_values:
            headers["X-Slipstream-Target-Headers"] = encode_header_values(target_header_values)
    else:
        request_url = target_url
        params = []
        headers = {
            **target_headers,
            "Content-Type": content_type,
            "Content-Length": str(expected),
            "Content-Range": f"bytes {chunk.start}-{chunk.end}/{file_size}",
            "X-Slipstream-Chunk-SHA256": sha256,
        }

    try:
        r = await client.put(
            request_url,
            params=params,
            headers=headers,
            content=body(),
            timeout=FETCH_TIMEOUT,
        )
        if r.status_code < 200 or r.status_code >= 300:
            raise UploadError(f"{lane.label} upload returned HTTP {r.status_code}: {r.text[:512]}")
        if lane.kind == "helper":
            try:
                data = r.json()
                if data.get("sha256") and data["sha256"] != sha256:
                    raise UploadError(f"{lane.label} relayed chunk with mismatched SHA-256")
            except ValueError:
                pass
    except (httpx.HTTPError, UploadError, OSError):
        if sent:
            progress.update(-sent)
        raise

    if sent != expected:
        progress.update(-sent)
        raise UploadError(f"short upload from {lane.label}: sent {sent} of {expected} bytes")
    return sha256


async def upload_worker(
    client: httpx.AsyncClient,
    lane: Lane,
    file_path: Path,
    target_url: str,
    file_size: int,
    target_headers: dict[str, str],
    target_header_values: list[str],
    content_type: str,
    secret: str,
    progress: tqdm,
    queue: asyncio.Queue[RangeChunk],
    stop_event: asyncio.Event,
    warnings: list[str],
    fatal_errors: list[str],
    max_chunk_attempts: int,
    manifest: dict,
    manifest_path: Path,
    manifest_lock: asyncio.Lock,
) -> None:
    consecutive_failures = 0
    while not stop_event.is_set():
        try:
            chunk = await asyncio.wait_for(queue.get(), timeout=0.2)
        except asyncio.TimeoutError:
            continue

        try:
            chunk.attempts += 1
            t0 = time.perf_counter()
            sha256 = await upload_chunk_once(
                client,
                lane,
                file_path,
                target_url,
                file_size,
                chunk,
                target_headers,
                target_header_values,
                content_type,
                secret,
                progress,
            )
            elapsed = time.perf_counter() - t0
            lane.chunks_done += 1
            lane.bytes_done += chunk.size
            lane.elapsed_s += elapsed
            await mark_upload_chunk_done(manifest, manifest_path, manifest_lock, chunk, sha256, lane)
            consecutive_failures = 0
        except (httpx.HTTPError, UploadError, OSError) as e:
            lane.errors += 1
            consecutive_failures += 1
            if chunk.attempts >= max_chunk_attempts:
                fatal_errors.append(
                    f"upload chunk {chunk.index} [{chunk.start}-{chunk.end}] failed "
                    f"after {chunk.attempts} attempts; last lane {lane.label}: {e}"
                )
                stop_event.set()
            else:
                warnings.append(f"{lane.label} failed upload chunk {chunk.index}: {e}")
                await asyncio.sleep(min(2.0, 0.25 * (2 ** min(chunk.attempts, 3))))
                await queue.put(chunk)
            if consecutive_failures >= 2:
                warnings.append(f"{lane.label} removed after repeated upload failures")
                return
        finally:
            queue.task_done()


async def run_upload_queue(
    client: httpx.AsyncClient,
    lanes: list[Lane],
    file_path: Path,
    target_url: str,
    file_size: int,
    target_headers: dict[str, str],
    target_header_values: list[str],
    content_type: str,
    secret: str,
    progress: tqdm,
    chunks: list[RangeChunk],
    max_chunk_attempts: int,
    manifest: dict,
    manifest_path: Path,
) -> tuple[list[str], list[str]]:
    queue: asyncio.Queue[RangeChunk] = asyncio.Queue()
    for chunk in chunks:
        queue.put_nowait(chunk)
    stop_event = asyncio.Event()
    warnings: list[str] = []
    fatal_errors: list[str] = []
    manifest_lock = asyncio.Lock()
    tasks = [
        asyncio.create_task(
            upload_worker(
                client,
                lane,
                file_path,
                target_url,
                file_size,
                target_headers,
                target_header_values,
                content_type,
                secret,
                progress,
                queue,
                stop_event,
                warnings,
                fatal_errors,
                max_chunk_attempts,
                manifest,
                manifest_path,
                manifest_lock,
            )
        )
        for lane in lanes
    ]
    join_task = asyncio.create_task(queue.join())
    try:
        while not join_task.done():
            if stop_event.is_set():
                break
            if all(task.done() for task in tasks):
                fatal_errors.append("all upload lanes stopped before the queue drained")
                stop_event.set()
                break
            await asyncio.sleep(0.1)
        if not stop_event.is_set():
            await join_task
    finally:
        stop_event.set()
        if not join_task.done():
            join_task.cancel()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return fatal_errors, warnings


async def upload_file(
    file_path: Path,
    target_url: str,
    coordinator: str,
    secret: str,
    force: bool,
    mode: str,
    resume: bool,
    max_helpers: int,
    chunk_size: int | None,
    probe_bytes: int,
    max_chunk_attempts: int,
    upload_protocol: str,
    target_header_values: list[str],
    content_type: str,
) -> int:
    if not file_path.exists() or not file_path.is_file():
        print(f"error: upload file does not exist: {file_path}", file=sys.stderr)
        return 2
    parsed = urlparse(target_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        print("error: upload target must be an absolute http(s) URL", file=sys.stderr)
        return 2

    try:
        target_headers = parse_headers(target_header_values)
    except argparse.ArgumentTypeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    file_size = file_path.stat().st_size
    limits = httpx.Limits(max_connections=200, max_keepalive_connections=100)
    async with httpx.AsyncClient(limits=limits, follow_redirects=True, timeout=30.0) as client:
        if upload_protocol == "single-put":
            if mode != "direct":
                print("warning: single-put upload uses direct mode only", file=sys.stderr)
            return await upload_single_put(client, file_path, target_url, target_headers, content_type)

        supports_chunks = await probe_upload_target(client, target_url, target_headers)
        if upload_protocol == "auto" and not supports_chunks:
            if mode in {"helpers", "hybrid"}:
                print(
                    "error: target did not advertise Content-Range upload support; "
                    "use --upload-protocol content-range if you know it supports chunked PUT",
                    file=sys.stderr,
                )
                return 2
            print("target did not advertise chunked upload support; using direct single PUT")
            return await upload_single_put(client, file_path, target_url, target_headers, content_type)
        if upload_protocol == "content-range" and not supports_chunks:
            print(
                "warning: target did not advertise chunked upload support; forcing Content-Range PUT",
                file=sys.stderr,
            )

        selected: list[HelperProbe] = []
        if mode != "direct":
            try:
                r = await client.get(
                    f"{coordinator.rstrip('/')}/helpers",
                    params={"destination": target_url},
                )
                r.raise_for_status()
                helpers = r.json().get("helpers", [])
                if not isinstance(helpers, list):
                    raise ValueError("coordinator response did not include a helper list")
            except (httpx.HTTPError, ValueError) as e:
                if mode == "helpers":
                    print(f"error: coordinator query failed: {e}", file=sys.stderr)
                    return 2
                print(f"warning: coordinator unavailable; using direct upload only: {e}", file=sys.stderr)
                helpers = []
            if helpers:
                selected = await select_upload_helpers(
                    client,
                    helpers,
                    secret,
                    max_helpers,
                    probe_bytes,
                )
            elif mode == "helpers":
                print("error: coordinator returned no helpers", file=sys.stderr)
                return 2

        lanes, lane_reason = choose_upload_lanes(mode, file_size, selected)
        if not lanes:
            print("error: no usable upload lane", file=sys.stderr)
            return 2

        fastest_probe = max((lane.probe_mbps for lane in lanes), default=0.0)
        actual_chunk_size = choose_chunk_size(file_size, len(lanes), chunk_size, fastest_probe)
        chunks = build_chunks(file_size, actual_chunk_size)
        manifest_path, manifest, pending_chunks, completed_bytes, resumed = prepare_upload_resume_state(
            file_path,
            target_url,
            actual_chunk_size,
            chunks,
            force,
            resume,
        )
        if not pending_chunks:
            manifest_path.unlink(missing_ok=True)
            print(f"upload already complete according to verified manifest: {file_path} -> {target_url}")
            return 0

        lane_labels = ", ".join(lane.label for lane in lanes)
        print(
            f"uploading {file_size / 1e6:.1f} MB via {lane_labels} ({lane_reason}) "
            f"using {len(pending_chunks)} pending / {len(manifest['chunks'])} total chunk"
            f"{'s' if len(manifest['chunks']) != 1 else ''}"
        )
        if resumed and completed_bytes:
            print(f"resuming upload manifest: {completed_bytes / 1e6:.1f} MB already marked done")

        with tqdm(
            total=file_size,
            initial=completed_bytes,
            unit="B",
            unit_scale=True,
            unit_divisor=1024,
        ) as progress:
            fatal_errors, warnings = await run_upload_queue(
                client,
                lanes,
                file_path,
                target_url,
                file_size,
                target_headers,
                target_header_values,
                content_type,
                secret,
                progress,
                pending_chunks,
                max_chunk_attempts,
                manifest,
                manifest_path,
            )
        if fatal_errors:
            print("\nerror: upload did not complete", file=sys.stderr)
            for err in fatal_errors[-8:]:
                print(f"  - {err}", file=sys.stderr)
            print(f"upload manifest kept for resume: {manifest_path}", file=sys.stderr)
            return 1
        if warnings:
            print(f"completed with {len(warnings)} recovered upload lane error(s)")

        manifest_path.unlink(missing_ok=True)
        for lane in lanes:
            if lane.bytes_done:
                mbps = lane.bytes_done * 8 / lane.elapsed_s / 1e6 if lane.elapsed_s > 0 else 0.0
                print(
                    f"lane {lane.label}: {lane.chunks_done} chunk(s), "
                    f"{lane.bytes_done / 1e6:.1f} MB, {mbps:.1f} Mbps"
                )
        print(f"uploaded: {file_path} -> {target_url} ({file_size} bytes)")
        return 0


def upload_cli_main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="slipstream upload",
        description="Upload a file through adaptive direct/helper chunk lanes when the receiver supports Content-Range PUT.",
    )
    p.add_argument("file", help="local file to upload")
    p.add_argument("url", help="absolute HTTP(S) upload target")
    p.add_argument(
        "-c",
        "--coordinator",
        default=os.environ.get("SLIPSTREAM_COORDINATOR", "http://localhost:8000"),
        help="coordinator base URL (env: SLIPSTREAM_COORDINATOR)",
    )
    p.add_argument(
        "-s",
        "--secret",
        default=os.environ.get("SLIPSTREAM_SECRET", ""),
        help="shared secret for helper auth (env: SLIPSTREAM_SECRET)",
    )
    p.add_argument("-f", "--force", action="store_true", help="ignore any existing upload manifest")
    p.add_argument(
        "--mode",
        choices=("auto", "direct", "hybrid", "helpers"),
        default="auto",
        help="lane selection mode (default: auto)",
    )
    p.add_argument(
        "--upload-protocol",
        choices=("auto", "content-range", "single-put"),
        default="auto",
        help="upload protocol (default: auto)",
    )
    p.add_argument(
        "--upload-header",
        action="append",
        default=[],
        help="header to forward to the upload target, e.g. 'Authorization: Bearer ...'",
    )
    p.add_argument(
        "--content-type",
        default="application/octet-stream",
        help="Content-Type for the upload body",
    )
    p.add_argument(
        "--no-resume",
        action="store_true",
        help="ignore any existing upload manifest and restart local upload state",
    )
    p.add_argument(
        "--max-helpers",
        type=int,
        default=0,
        help="maximum helpers to select after probing (default: all usable helpers)",
    )
    p.add_argument(
        "--chunk-size",
        type=parse_size,
        default=None,
        help="fixed chunk size, e.g. 32m or 64m (default: auto)",
    )
    p.add_argument(
        "--probe-bytes",
        type=parse_size,
        default=DEFAULT_PROBE_BYTES,
        help="bytes to upload to each helper when scoring it (default: 256k)",
    )
    p.add_argument(
        "--chunk-attempts",
        type=int,
        default=5,
        help="max attempts for an upload chunk before failing (default: 5)",
    )
    args = p.parse_args(argv)

    if args.max_helpers < 0:
        print("error: --max-helpers must be >= 0", file=sys.stderr)
        sys.exit(2)
    if args.chunk_attempts < 1:
        print("error: --chunk-attempts must be >= 1", file=sys.stderr)
        sys.exit(2)

    try:
        rc = asyncio.run(
            upload_file(
                Path(args.file),
                args.url,
                args.coordinator,
                args.secret,
                args.force,
                args.mode,
                not args.no_resume,
                args.max_helpers,
                args.chunk_size,
                args.probe_bytes,
                args.chunk_attempts,
                args.upload_protocol,
                args.upload_header,
                args.content_type,
            )
        )
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        print(
            f"upload manifest kept for resume: {upload_manifest_path_for(Path(args.file), args.url)}",
            file=sys.stderr,
        )
        sys.exit(130)
    sys.exit(rc)


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "upload":
        upload_cli_main(sys.argv[2:])
        return

    p = argparse.ArgumentParser(
        prog="slipstream",
        description="Download a file through adaptive direct/helper ranged fetch lanes.",
    )
    p.add_argument("url", help="source URL to download")
    p.add_argument("-o", "--output", help="output path (default: filename from URL)")
    p.add_argument(
        "-c",
        "--coordinator",
        default=os.environ.get("SLIPSTREAM_COORDINATOR", "http://localhost:8000"),
        help="coordinator base URL (env: SLIPSTREAM_COORDINATOR)",
    )
    p.add_argument(
        "-s",
        "--secret",
        default=os.environ.get("SLIPSTREAM_SECRET", ""),
        help="shared secret for helper auth (env: SLIPSTREAM_SECRET)",
    )
    p.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="overwrite output if it already exists",
    )
    p.add_argument(
        "--mode",
        choices=("auto", "direct", "hybrid", "helpers"),
        default="auto",
        help="lane selection mode (default: auto)",
    )
    p.add_argument(
        "--no-resume",
        action="store_true",
        help="ignore any existing .part manifest and restart the partial download",
    )
    p.add_argument(
        "--max-helpers",
        type=int,
        default=0,
        help="maximum helpers to select after probing (default: all usable helpers)",
    )
    p.add_argument(
        "--chunk-size",
        type=parse_size,
        default=None,
        help="fixed range chunk size, e.g. 32m or 64m (default: auto)",
    )
    p.add_argument(
        "--probe-bytes",
        type=parse_size,
        default=DEFAULT_PROBE_BYTES,
        help="bytes to fetch through each helper when scoring it (default: 256k)",
    )
    p.add_argument(
        "--no-helper-probe",
        action="store_true",
        help="skip destination probing and use coordinator order",
    )
    p.add_argument(
        "--probe-helpers",
        action="store_true",
        help="force destination probing even when all helpers will be used",
    )
    p.add_argument(
        "--chunk-attempts",
        type=int,
        default=5,
        help="max attempts for a chunk across helpers before failing (default: 5)",
    )
    args = p.parse_args()

    if args.max_helpers < 0:
        print("error: --max-helpers must be >= 0", file=sys.stderr)
        sys.exit(2)
    if args.chunk_attempts < 1:
        print("error: --chunk-attempts must be >= 1", file=sys.stderr)
        sys.exit(2)

    parsed = urlparse(args.url)
    if parsed.scheme not in ("http", "https"):
        print(f"error: unsupported URL scheme {parsed.scheme!r}", file=sys.stderr)
        sys.exit(2)
    if not parsed.hostname:
        print("error: URL has no host", file=sys.stderr)
        sys.exit(2)

    output = Path(args.output) if args.output else Path(safe_filename(args.url))

    try:
        rc = asyncio.run(
            download(
                args.url,
                output,
                args.coordinator,
                args.secret,
                args.force,
                args.mode,
                not args.no_resume,
                args.max_helpers,
                args.chunk_size,
                args.probe_bytes,
                args.no_helper_probe,
                args.probe_helpers,
                args.chunk_attempts,
            )
        )
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        print(f"partial state kept for resume: {part_path_for(output)}", file=sys.stderr)
        sys.exit(130)
    sys.exit(rc)


if __name__ == "__main__":
    main()
