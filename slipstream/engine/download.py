"""Download engine: fetches ranges across lanes, writing into a .part file."""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx
from tqdm import tqdm

from ..billing import record_billing_event
from ..chunking import build_chunks, choose_chunk_size
from ..constants import (
    FETCH_TIMEOUT,
    KIB,
    MIB,
    SKIP_HELPERS_DIRECT_MBPS_FLOOR,
    SKIP_HELPERS_FILE_SIZE_CEILING,
    STREAM_CHUNK_SIZE,
    relay_crypto_policy_from_env,
)
from ..crypto.relay import (
    RELAY_CRYPTO_VERSION,
    RelayCryptoError,
    decrypt_record_stream,
    relay_request_aad,
)
from ..net import make_async_client, parse_bind_addresses
from ..relay_policy import filter_helper_urls_for_policy, require_https_helpers
from ..transforms.selective_compression import (
    selective_compression_mode,
    should_prefer_gzip_whole_object,
)
from ..errors import DownloadError
from ..manifests.download import (
    make_manifest,
    manifest_path_for,
    mark_chunk_done,
    part_path_for,
    prepare_resume_state,
)
from ..manifests.receipts import write_download_receipt
from ..leases import TransferLease, TransferLeaseError
from ..models import DirectProbe, HelperProbe, Lane, RangeChunk, SourceInfo
from ..peers import PeerRegistry, probe_peer
from ..planner import (
    PlanningResult,
    PriorsStore,
    TransferIntent,
    explain_planning_result,
)
from ..planner.core import (
    PRIOR_DISCOUNT,
    PRIOR_MAX_LIFT_FACTOR,
    direct_lane_from_probe,
    plan as planner_plan,
)
from ..planner.models import Direction, LaneCapability
from ..probes.direct import probe_direct
from ..probes.helpers import select_helpers
from ..probes.source import (
    SOURCE_CONTENT_RANGE_HEADER,
    SOURCE_CHANGED_HEADER,
    SOURCE_ETAG_HEADER,
    SOURCE_LAST_MODIFIED_HEADER,
    parse_content_range,
    resolve_source,
    source_condition_headers,
    strong_etag,
    validate_source_validators,
)
from ..scoring import choose_lanes
from ..telemetry import Event, EventKind, get_emitter
from ..utils import hash_file, open_private_binary, url_origin, write_file_at
from .relay_fetch import RelayFetchContext
from .planner_glue import (
    LaneRetiredError,
    await_lane_operation,
    build_device_context,
    default_priors,
    direct_standby_from_result,
    emit_plan_selected,
    live_replan_task,
    new_transfer_id,
    plan_to_engine_lanes,
    report_helper_outcomes,
    update_priors_from_lanes,
)

LARGE_DIRECT_PROBE_BYTES = 1 * MIB
HUGE_DIRECT_PROBE_BYTES = 4 * MIB
LARGE_DIRECT_PROBE_THRESHOLD = 256 * MIB
HUGE_DIRECT_PROBE_THRESHOLD = 1024 * MIB
LARGE_HELPER_PROBE_BYTES = 512 * KIB
HUGE_HELPER_PROBE_BYTES = 1 * MIB
LARGE_HELPER_PROBE_THRESHOLD = 512 * MIB
HUGE_HELPER_PROBE_THRESHOLD = 1024 * MIB


class SourceChangedError(DownloadError):
    """The resolved representation changed after transfer planning began."""


async def fetch_range_once(
    client: httpx.AsyncClient,
    lane: Lane,
    source_url: str,
    start: int,
    end: int,
    fd: int,
    secret: str,
    progress: tqdm,
    source_size: int | None = None,
    source_etag: str | None = None,
    source_last_modified: str | None = None,
    relay_ctx: RelayFetchContext | None = None,
) -> tuple[str, bool]:
    """Fetch one byte range through ``lane``, writing at the correct offset.

    Returns ``(sha256_hex, cache_hit)``. Progress is rolled back on failure so
    a retry does not double-count bytes.

    When ``source_size`` is known and the range covers the whole file, the
    direct-lane path drops the Range header and accepts a 200 OK response.
    Some servers deliver 200 responses meaningfully faster than the
    semantically-equivalent 206 responses; this matches curl's wire format
    for the single-lane-whole-file case.
    """
    expected = end - start + 1
    whole_file = (
        lane.kind == "direct"
        and source_size is not None
        and start == 0
        and end == source_size - 1
    )
    request_url, params, headers, require_partial = _lane_request(
        lane,
        source_url,
        start,
        end,
        secret,
        whole_file=whole_file,
        source_size=source_size,
        source_etag=source_etag,
        source_last_modified=source_last_modified,
    )
    sess = None
    if relay_ctx and lane.kind in ("helper", "peer") and lane.helper_url:
        sess = await relay_ctx.ensure(client, lane.helper_url)
        if sess:
            headers = {**headers, "X-Slipstream-Client-Pub": sess.client_pub_b64}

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
            follow_redirects=False,
        ) as r:
            if (
                lane.kind in ("helper", "peer")
                and r.headers.get(SOURCE_CHANGED_HEADER) == "1"
            ):
                raise SourceChangedError(
                    f"{lane.label}: helper reported that the source representation changed"
                )
            if require_partial and r.status_code != 206:
                if headers.get("If-Range") and r.status_code in {200, 412}:
                    raise SourceChangedError(
                        "source changed after it was resolved "
                        f"(conditional range returned HTTP {r.status_code})"
                    )
                r.raise_for_status()
                raise DownloadError(f"direct range returned HTTP {r.status_code}")
            if (
                lane.kind == "direct"
                and not require_partial
                and headers.get("If-Match", headers.get("If-Unmodified-Since"))
                and r.status_code == 412
            ):
                raise SourceChangedError(
                    "source changed after it was resolved (conditional GET failed)"
                )
            r.raise_for_status()
            _validate_download_response(
                r,
                lane,
                start,
                end,
                source_size,
                source_etag,
                source_last_modified,
            )
            cache_hit = r.headers.get("x-slipstream-cache", "").upper() == "HIT"
            enc_version = r.headers.get("x-slipstream-enc", "").strip().lower()
            if enc_version and enc_version != RELAY_CRYPTO_VERSION:
                raise DownloadError(
                    f"{lane.label}: unsupported relay encryption version "
                    f"{enc_version!r}"
                )
            enc = enc_version == RELAY_CRYPTO_VERSION
            if sess and not enc:
                raise DownloadError(
                    f"{lane.label}: relay crypto enabled but helper returned plaintext "
                    f"(missing X-Slipstream-Enc)"
                )
            if enc and sess is None:
                raise DownloadError(
                    f"{lane.label}: unexpected encrypted relay response without a session"
                )
            plain_hdr = r.headers.get("x-slipstream-plain-bytes")
            if plain_hdr is not None:
                try:
                    if int(plain_hdr) != expected:
                        raise DownloadError(
                            f"{lane.label}: X-Slipstream-Plain-Bytes mismatch "
                            f"(expected {expected}, got {plain_hdr})"
                        )
                except ValueError as e:
                    raise DownloadError(
                        f"{lane.label}: invalid X-Slipstream-Plain-Bytes header"
                    ) from e

            if enc and sess is not None:
                try:
                    aad_context = relay_request_aad(
                        source_url,
                        start,
                        end,
                        source_etag,
                        source_last_modified,
                    )
                    async for data in decrypt_record_stream(
                        r.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE),
                        sess.aes_key,
                        expected_plaintext=expected,
                        aad_context=aad_context,
                        seen_initial_nonces=sess.seen_initial_nonces,
                    ):
                        if received + len(data) > expected:
                            raise DownloadError(
                                f"long read from {lane.label}: got more than {expected} bytes"
                            )
                        write_file_at(fd, data, pos)
                        hasher.update(data)
                        pos += len(data)
                        received += len(data)
                        progress.update(len(data))
                except RelayCryptoError as e:
                    raise DownloadError(f"{lane.label}: relay decrypt failed: {e}") from e
            else:
                async for data in r.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE):
                    if received + len(data) > expected:
                        raise DownloadError(
                            f"long read from {lane.label}: got more than {expected} bytes"
                        )
                    write_file_at(fd, data, pos)
                    hasher.update(data)
                    pos += len(data)
                    received += len(data)
                    progress.update(len(data))

        if received != expected:
            raise DownloadError(
                f"short read from {lane.label}: got {received} of {expected} bytes"
            )
    except (httpx.HTTPError, DownloadError, OSError, asyncio.CancelledError):
        if received:
            progress.update(-received)
        raise
    return hasher.hexdigest(), cache_hit


def _lane_request(
    lane: Lane,
    source_url: str,
    start: int,
    end: int,
    secret: str,
    whole_file: bool = False,
    source_size: int | None = None,
    source_etag: str | None = None,
    source_last_modified: str | None = None,
) -> tuple[str, dict | None, dict, bool]:
    """Resolve a range request to (url, params, headers, require_206)."""
    if lane.kind in ("helper", "peer"):
        if not lane.helper_url:
            raise DownloadError(f"{lane.kind} lane has no helper URL")
        peer_secret = _secret_for_lane(lane, secret)
        headers = {"Authorization": f"Bearer {peer_secret}"} if peer_secret else {}
        params: dict[str, int | str] = {"url": source_url, "start": start, "end": end}
        if source_size is not None:
            params["size"] = source_size
        if source_etag:
            params["etag"] = source_etag
        if source_last_modified:
            params["last_modified"] = source_last_modified
        return (
            f"{lane.helper_url.rstrip('/')}/fetch",
            params,
            headers,
            False,
        )
    if whole_file:
        # Phase 2.7.2: single-chunk direct that covers the whole file - send a
        # plain GET like curl does. Some servers deliver 200 OK materially
        # faster than the semantically-equivalent 206 Partial Content.
        headers = {
            "Accept-Encoding": "identity",
            **source_condition_headers(
                source_etag, source_last_modified, range_request=False
            ),
        }
        return source_url, None, headers, False
    headers = {
        "Range": f"bytes={start}-{end}",
        "Accept-Encoding": "identity",
        **source_condition_headers(source_etag, source_last_modified, range_request=True),
    }
    return source_url, None, headers, True


def _validate_download_response(
    response: httpx.Response,
    lane: Lane,
    expected_start: int,
    expected_end: int,
    expected_total: int | None,
    expected_etag: str | None,
    expected_last_modified: str | None,
) -> None:
    """Validate response placement and identity before writing any bytes."""
    if lane.kind in ("helper", "peer"):
        range_value = response.headers.get(SOURCE_CONTENT_RANGE_HEADER)
        if range_value is None:
            raise DownloadError(
                f"{lane.label}: helper did not provide source range proof; "
                "upgrade the helper before using it for downloads"
            )
        range_header = SOURCE_CONTENT_RANGE_HEADER
        etag_header = SOURCE_ETAG_HEADER
        last_modified_header = SOURCE_LAST_MODIFIED_HEADER
    elif response.status_code == 206:
        range_value = response.headers.get("Content-Range")
        range_header = "Content-Range"
        etag_header = "ETag"
        last_modified_header = "Last-Modified"
    else:
        range_value = None
        range_header = "Content-Range"
        etag_header = "ETag"
        last_modified_header = "Last-Modified"

    if range_value is not None:
        try:
            actual_start, actual_end, actual_total = parse_content_range(range_value)
        except DownloadError as e:
            raise DownloadError(f"{lane.label}: {e}") from e
        if (actual_start, actual_end) != (expected_start, expected_end):
            raise DownloadError(
                f"{lane.label}: {range_header} mismatch: requested bytes "
                f"{expected_start}-{expected_end}, got "
                f"{actual_start}-{actual_end}/{actual_total}"
            )
        if expected_total is not None and actual_total != expected_total:
            raise SourceChangedError(
                f"source size changed: expected {expected_total} bytes, "
                f"got {actual_total}"
            )
    elif response.status_code == 206:
        # A 206 without Content-Range is never safe to place in a sparse file.
        raise DownloadError(f"{lane.label}: invalid or missing Content-Range")

    try:
        validate_source_validators(
            response.headers,
            expected_etag,
            expected_last_modified,
            etag_header=etag_header,
            last_modified_header=last_modified_header,
        )
    except DownloadError as e:
        raise SourceChangedError(str(e)) from e


def _secret_for_lane(lane: Lane, default_secret: str) -> str:
    """Return the auth secret for ``lane``.

    Remote helpers usually share the global ``SLIPSTREAM_SECRET``. LAN peers
    may carry their own secret from the peer registry, which takes precedence
    once it is attached to the engine lane.
    """
    return lane.auth_secret if lane.auth_secret is not None else default_secret


async def _worker_loop(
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
    source_size: int | None = None,
    source_etag: str | None = None,
    source_last_modified: str | None = None,
    relay_ctx: RelayFetchContext | None = None,
) -> None:
    consecutive_failures = 0

    while not stop_event.is_set():
        if not lane.active:
            return
        if lane.standby:
            await asyncio.sleep(0.2)
            continue
        try:
            chunk = await asyncio.wait_for(queue.get(), timeout=0.2)
        except asyncio.TimeoutError:
            continue

        if not lane.active:
            await queue.put(chunk)
            queue.task_done()
            return

        try:
            chunk.attempts += 1
            t0 = time.perf_counter()
            sha256, cache_hit = await await_lane_operation(
                lambda: fetch_range_once(
                    client,
                    lane,
                    source_url,
                    chunk.start,
                    chunk.end,
                    fd,
                    secret,
                    progress,
                    source_size=source_size,
                    source_etag=source_etag,
                    source_last_modified=source_last_modified,
                    relay_ctx=relay_ctx,
                ),
                lane,
            )
            elapsed = time.perf_counter() - t0
            lane.chunks_done += 1
            lane.bytes_done += chunk.size
            lane.elapsed_s += elapsed
            if cache_hit:
                lane.cache_hits += 1
                lane.cache_bytes += chunk.size
                lane.cache_elapsed_s += elapsed
            await mark_chunk_done(manifest, manifest_path, manifest_lock, chunk, sha256, lane)
            consecutive_failures = 0
        except LaneRetiredError:
            chunk.attempts = max(0, chunk.attempts - 1)
            await queue.put(chunk)
            warnings.append(f"{lane.label} retired; reassigned in-flight chunk {chunk.index}")
            return
        except SourceChangedError as e:
            lane.errors += 1
            fatal_errors.append(
                f"source representation changed while fetching chunk {chunk.index} "
                f"[{chunk.start}-{chunk.end}]: {e}; restart to resolve the new source"
            )
            stop_event.set()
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


async def _worker(
    shared_client: httpx.AsyncClient,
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
    source_size: int | None = None,
    source_etag: str | None = None,
    source_last_modified: str | None = None,
    relay_ctx: RelayFetchContext | None = None,
) -> None:
    """Per-lane worker; uses a dedicated bound client for multi-WAN direct legs."""
    if lane.local_bind:
        async with make_async_client(local_address=lane.local_bind) as bound:
            await _worker_loop(
                bound,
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
                source_size=source_size,
                source_etag=source_etag,
                source_last_modified=source_last_modified,
                relay_ctx=relay_ctx,
            )
    else:
        await _worker_loop(
            shared_client,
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
            source_size=source_size,
            source_etag=source_etag,
            source_last_modified=source_last_modified,
            relay_ctx=relay_ctx,
        )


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
    source_size: int | None = None,
    source_etag: str | None = None,
    source_last_modified: str | None = None,
    relay_ctx: RelayFetchContext | None = None,
) -> tuple[list[str], list[str]]:
    """Run a work-stealing chunk queue across all ``lanes`` until drain or stop."""
    queue: asyncio.Queue[RangeChunk] = asyncio.Queue()
    for chunk in chunks:
        queue.put_nowait(chunk)

    stop_event = asyncio.Event()
    warnings: list[str] = []
    fatal_errors: list[str] = []
    manifest_lock = asyncio.Lock()
    tasks = [
        asyncio.create_task(
            _worker(
                client, lane, source_url, fd, secret, progress, queue, stop_event,
                warnings, fatal_errors, max_chunk_attempts, manifest, manifest_path,
                manifest_lock, source_size=source_size, relay_ctx=relay_ctx,
                source_etag=source_etag,
                source_last_modified=source_last_modified,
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


async def _fetch_head_bytes(client: httpx.AsyncClient, url: str, n: int) -> bytes:
    """First ``n`` bytes via Range GET (identity) for compressibility sampling."""
    if n <= 0:
        return b""
    headers = {"Range": f"bytes=0-{n - 1}", "Accept-Encoding": "identity"}
    try:
        async with client.stream(
            "GET",
            url,
            headers=headers,
            timeout=FETCH_TIMEOUT,
            follow_redirects=False,
        ) as response:
            response.raise_for_status()
            if response.status_code != 206:
                return b""
            sample = bytearray()
            async for chunk in response.aiter_raw(chunk_size=STREAM_CHUNK_SIZE):
                if len(sample) + len(chunk) > n:
                    return b""
                sample.extend(chunk)
    except httpx.HTTPError:
        return b""
    return bytes(sample) if len(sample) == n else b""


def _commit_completed_download(tmp: Path, output: Path, *, overwrite: bool) -> bool:
    """Atomically expose a completed part without clobbering a surprise file."""
    try:
        if not stat.S_ISREG(tmp.lstat().st_mode):
            raise OSError("completed partial path is no longer a regular file")
        if overwrite:
            os.replace(tmp, output)
        else:
            # A hard link provides portable no-replace semantics: creation is
            # atomic and fails if another process created the destination after
            # our initial existence check.
            os.link(tmp, output, follow_symlinks=False)
            tmp.unlink()
    except FileExistsError:
        print(
            f"error: {output} appeared while downloading; completed data remains at {tmp}",
            file=sys.stderr,
        )
        return False
    except OSError as exc:
        print(
            f"error: could not finalize {output}: {exc}; completed data remains at {tmp}",
            file=sys.stderr,
        )
        return False
    return True


async def download_direct_whole(
    client: httpx.AsyncClient,
    source: SourceInfo,
    output: Path,
    force: bool,
    *,
    write_receipt: bool = False,
    expected_sha256: str | None = None,
    allow_compression_probe: bool = True,
) -> int:
    """Fallback: single streaming GET for sources that do not support ranges."""
    tmp = part_path_for(output)
    if force:
        tmp.unlink(missing_ok=True)
        manifest_path_for(output).unlink(missing_ok=True)

    transfer_id = new_transfer_id()
    get_emitter().emit(
        Event(
            kind=EventKind.TRANSFER_STARTED,
            transfer_id=transfer_id,
            payload={"url": source.final_url, "size": source.size, "mode": "direct"},
        )
    )

    cm = selective_compression_mode() if allow_compression_probe else "off"
    stream_headers: dict[str, str] = {}
    gzip_note = ""
    if cm == "off":
        stream_headers["Accept-Encoding"] = "identity"
    elif cm == "on":
        gzip_note = " (gzip allowed)"
    else:
        sample_n = min(256 * KIB, source.size)
        sample = await _fetch_head_bytes(client, source.final_url, sample_n)
        if sample and should_prefer_gzip_whole_object(sample):
            gzip_note = " (selective gzip)"
        else:
            stream_headers["Accept-Encoding"] = "identity"
    stream_headers.update(
        source_condition_headers(source.etag, source.last_modified, range_request=False)
    )

    received = 0
    try:
        with open_private_binary(tmp, "wb") as f, tqdm(
            total=source.size, unit="B", unit_scale=True, unit_divisor=1024
        ) as progress:
            t_wall0 = time.perf_counter()
            async with client.stream(
                "GET",
                source.final_url,
                headers=stream_headers,
                timeout=FETCH_TIMEOUT,
                follow_redirects=False,
            ) as r:
                r.raise_for_status()
                if r.status_code != 200:
                    raise DownloadError(
                        f"direct whole-file GET returned unexpected HTTP {r.status_code}"
                    )
                validate_source_validators(
                    r.headers,
                    source.etag,
                    source.last_modified,
                )
                content_encoding = r.headers.get("content-encoding", "identity").lower()
                if content_encoding in {"", "identity"} and "content-length" in r.headers:
                    try:
                        response_size = int(r.headers["content-length"])
                    except ValueError:
                        response_size = source.size
                    if response_size != source.size:
                        raise DownloadError(
                            f"direct response size changed: expected {source.size}, "
                            f"got {response_size}"
                        )
                async for data in r.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE):
                    if received + len(data) > source.size:
                        raise DownloadError(
                            f"long direct download: got more than {source.size} bytes"
                        )
                    f.write(data)
                    received += len(data)
                    progress.update(len(data))
            wall_s = time.perf_counter() - t_wall0
        if received != source.size:
            raise DownloadError(f"short direct download: got {received} of {source.size} bytes")
    except (httpx.HTTPError, DownloadError, OSError) as e:
        print(f"\nerror: direct download failed: {e}", file=sys.stderr)
        tmp.unlink(missing_ok=True)
        get_emitter().emit(
            Event(
                kind=EventKind.TRANSFER_FAILED,
                transfer_id=transfer_id,
                payload={"error": str(e)},
            )
        )
        return 1

    if expected_sha256:
        actual_sha256 = hash_file(tmp)
        if actual_sha256 != expected_sha256:
            tmp.unlink(missing_ok=True)
            print(
                f"error: downloaded SHA-256 mismatch: expected {expected_sha256}, "
                f"got {actual_sha256}",
                file=sys.stderr,
            )
            get_emitter().emit(
                Event(
                    kind=EventKind.TRANSFER_FAILED,
                    transfer_id=transfer_id,
                    payload={"error": "whole-file SHA-256 mismatch"},
                )
            )
            return 1

    if not _commit_completed_download(tmp, output, overwrite=force):
        return 2
    effective_mbps = _effective_transfer_mbps(received, wall_s)
    device = build_device_context()
    cap_line = _downlink_cap_line(effective_mbps, device.downlink_cap_mbps)
    if write_receipt:
        receipt_path = write_download_receipt(
            output,
            source.final_url,
            size=source.size,
            wall_time_s=wall_s,
            lanes=[Lane(kind="direct", label="direct", bytes_done=source.size, elapsed_s=wall_s)],
        )
        print(f"receipt: {receipt_path}")
    print(
        f"completed in {wall_s:.1f}s wall-clock (direct whole-file GET{gzip_note})\n"
        f"effective throughput: {effective_mbps:.1f} Mbps{cap_line}\n"
        f"done: {output} ({source.size} bytes, direct)"
    )
    get_emitter().emit(
        Event(
            kind=EventKind.TRANSFER_COMPLETED,
            transfer_id=transfer_id,
            payload={
                "size": source.size,
                "wall_time_s": round(wall_s, 3),
                "effective_mbps": round(effective_mbps, 3),
                "lanes": [{"label": "direct", "bytes_done": source.size}],
            },
        )
    )
    record_billing_event(
        direction="download",
        bytes_total=source.size,
        resource_url=source.final_url,
        transfer_id=transfer_id,
    )
    return 0


async def _fetch_helpers_from_coordinator(
    client: httpx.AsyncClient, coordinator: str, destination: str
) -> list[str]:
    r = await client.get(
        f"{coordinator.rstrip('/')}/helpers",
        params={"destination": url_origin(destination)},
    )
    r.raise_for_status()
    helpers = r.json().get("helpers", [])
    if not isinstance(helpers, list):
        raise ValueError("coordinator response did not include a helper list")
    return helpers


async def _download_ranged(
    probe: httpx.AsyncClient,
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
    allow_fast_direct_skip: bool,
    max_chunk_attempts: int,
    *,
    use_planner: bool,
    peer_registry: PeerRegistry | None,
    write_receipt: bool = False,
    expected_sha256: str | None = None,
) -> int:
    """Inner body for range-capable downloads (shared by :func:`download`)."""
    try:
        source = await resolve_source(probe, url)
    except DownloadError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    stable_validator = strong_etag(source.etag) or source.last_modified
    if source.supports_ranges and not stable_validator and not expected_sha256:
        if mode == "helpers":
            print(
                "error: helpers mode requires a strong ETag, Last-Modified, or "
                "caller-supplied --sha256 to prevent mixed source versions",
                file=sys.stderr,
            )
            return 2
        print(
            "source has no stable validator; using one direct request to avoid "
            "mixing object versions (provide --sha256 to enable ranged lanes)",
            file=sys.stderr,
        )
        return await download_direct_whole(
            probe,
            source,
            output,
            force,
            write_receipt=write_receipt,
            allow_compression_probe=False,
        )

    if not source.supports_ranges:
        if mode == "helpers":
            print("error: helpers mode requires a range-supporting source", file=sys.stderr)
            return 2
        print(f"downloading {source.size / 1e6:.1f} MB via direct path")
        return await download_direct_whole(
            probe,
            source,
            output,
            force,
            write_receipt=write_receipt,
            expected_sha256=expected_sha256,
        )

    direct_probe_bytes = _direct_probe_bytes_for_size(source.size, probe_bytes)
    if direct_probe_bytes > probe_bytes and mode not in {"direct", "helpers"}:
        print(f"large transfer direct probe: {direct_probe_bytes / 1e6:.1f} MB")

    direct_probe = None
    extra_direct_probes: list[DirectProbe] = []
    binds = parse_bind_addresses()
    # Multi-WAN: one range probe per local bind (helpers-only mode skips this).
    if binds and mode != "helpers":
        for addr in binds:
            async with make_async_client(local_address=addr) as bound:
                p = await probe_direct(
                    bound, source.final_url, source.size, direct_probe_bytes
                )
            if p.ok:
                extra_direct_probes.append(
                    DirectProbe(
                        ok=p.ok,
                        probe_mbps=p.probe_mbps,
                        first_byte_ms=p.first_byte_ms,
                        score=p.score,
                        error=p.error,
                        bind_address=addr,
                    )
                )
                extra = (
                    f"; {p.first_byte_ms:.0f} ms first byte"
                    if p.first_byte_ms is not None
                    else ""
                )
                print(f"direct lane ({addr}): {p.probe_mbps:.1f} Mbps probe{extra}")
            else:
                print(
                    f"warning: direct range probe failed on {addr}: {p.error}",
                    file=sys.stderr,
                )
    # Phase 2.7: the direct probe only exists to score direct against
    # helpers. In --mode direct we aren't considering helpers at all, so
    # the probe is ~1-2s of pure overhead on high-RTT links. Skip it.
    elif mode not in {"helpers", "direct"}:
        direct_probe = await probe_direct(
            probe, source.final_url, source.size, direct_probe_bytes
        )
        if direct_probe.ok:
            extra = (
                f"; {direct_probe.first_byte_ms:.0f} ms first byte"
                if direct_probe.first_byte_ms is not None
                else ""
            )
            print(f"direct lane: {direct_probe.probe_mbps:.1f} Mbps probe{extra}")
        else:
            print(
                f"warning: direct range probe failed: {direct_probe.error}",
                file=sys.stderr,
            )

    selected: list[HelperProbe] = []
    peer_probes: list[HelperProbe] = []
    registry = peer_registry if peer_registry is not None else PeerRegistry.from_defaults()
    # Phase 2.4: share one priors store between the skip heuristic and the
    # planner so the "is this helper worth probing?" check benefits from
    # the same post-transfer history the planner uses.
    priors = default_priors()

    if mode != "direct":
        helpers: list[str] = []
        skip_probe_signal = _best_direct_probe_for_skip(direct_probe, extra_direct_probes)
        skip_reason = (
            ""
            if force_probe or not allow_fast_direct_skip
            else _auto_skip_helpers_reason(
                mode,
                source.size,
                skip_probe_signal,
                priors=priors,
                destination_url=source.final_url,
            )
        )
        if skip_reason:
            print(f"skipping helper discovery: {skip_reason}")
        else:
            try:
                helpers = await _fetch_helpers_from_coordinator(
                    probe, coordinator, source.final_url
                )
                helpers = filter_helper_urls_for_policy(
                    helpers, coordinator_url=coordinator
                )
            except (httpx.HTTPError, ValueError) as e:
                msg = f"coordinator unavailable ({e})"
                helpers = []
                if mode == "helpers" and not registry:
                    print(f"error: {msg} and no peers configured", file=sys.stderr)
                    return 2
                print(f"warning: {msg}; using direct + any peers", file=sys.stderr)

        if helpers:
            helper_probe_bytes = _helper_probe_bytes_for_size(source.size, probe_bytes)
            helper_force_probe = _force_helper_probe_for_size(
                mode, source.size, force_probe
            )
            if helper_probe_bytes > probe_bytes:
                print(f"large transfer helper probe: {helper_probe_bytes / 1e6:.1f} MB")
            selected = await select_helpers(
                probe, helpers, source.final_url, source.size, secret,
                max_helpers, helper_probe_bytes, skip_probe, helper_force_probe,
                source_etag=source.etag,
                source_last_modified=source.last_modified,
            )
        elif mode == "helpers" and not registry and not skip_reason:
            print("error: coordinator returned no helpers", file=sys.stderr)
            return 2

        if registry:
            peer_probes = await _probe_peers(
                probe, registry, source.final_url, source.size, probe_bytes
            )

    transfer_id = new_transfer_id()
    planning_result: PlanningResult | None = None

    get_emitter().emit(
        Event(
            kind=EventKind.TRANSFER_STARTED,
            transfer_id=transfer_id,
            payload={
                "url": source.final_url,
                "size": source.size,
                "mode": mode,
                "planner": use_planner,
            },
        )
    )

    if use_planner:
        intent = TransferIntent(
            direction=Direction.DOWNLOAD,
            source_url=source.final_url,
            target=output,
            size_hint=source.size,
            mode=mode,
            max_helpers=max_helpers,
            chunk_size=chunk_size,
        )
        planning_result = planner_plan(
            intent=intent,
            direct_probe=direct_probe,
            helper_probes=selected,
            peer_probes=peer_probes,
            device=build_device_context(),
            priors=priors,
            extra_direct_probes=extra_direct_probes if extra_direct_probes else None,
        )
        lanes = plan_to_engine_lanes(planning_result.chosen.plan)
        standby_lanes, standby_plan_lanes = direct_standby_from_result(planning_result)
        lane_reason = f"planner: {planning_result.chosen.plan.rationale}"
        emit_plan_selected(transfer_id, planning_result)
        print(f"planner horizon: {planning_result.horizon}")
        print(
            f"planner expected completion estimate: "
            f"{planning_result.chosen.expected_seconds:.1f}s "
            f"transfer + finalize (excludes setup probes already paid) "
            f"- plan: {planning_result.chosen.plan.rationale}"
        )
        print(f"planner explanation: {explain_planning_result(planning_result)}")
    else:
        standby_lanes = []
        standby_plan_lanes = ()
        relays = [*selected, *peer_probes]
        lanes, lane_reason = choose_lanes(
            mode,
            source.size,
            direct_probe,
            relays,
            extra_direct_probes=extra_direct_probes if extra_direct_probes else None,
        )
        if peer_probes:
            lane_reason += f" (+{len(peer_probes)} peer)"

    if not lanes:
        print("error: no usable download lane", file=sys.stderr)
        return 2

    fastest_probe = max((lane.probe_mbps for lane in lanes), default=0.0)
    actual_chunk_size = choose_chunk_size(source.size, len(lanes), chunk_size, fastest_probe)
    chunks = build_chunks(source.size, actual_chunk_size)
    try:
        tmp, manifest_path, manifest, pending_chunks, completed_bytes, resumed = (
            prepare_resume_state(
                output, source, actual_chunk_size, chunks, force, resume
            )
        )
    except (DownloadError, OSError) as exc:
        print(f"error: could not prepare resumable output: {exc}", file=sys.stderr)
        return 2
    if not pending_chunks:
        if expected_sha256:
            actual_sha256 = hash_file(tmp)
            if actual_sha256 != expected_sha256:
                tmp.unlink(missing_ok=True)
                manifest_path.unlink(missing_ok=True)
                print(
                    f"error: resumed SHA-256 mismatch: expected {expected_sha256}, "
                    f"got {actual_sha256}; partial state discarded",
                    file=sys.stderr,
                )
                return 1
        if not _commit_completed_download(tmp, output, overwrite=force):
            return 2
        manifest_path.unlink(missing_ok=True)
        print(f"done: {output} ({source.size} bytes, resumed from complete manifest)")
        get_emitter().emit(
            Event(
                kind=EventKind.TRANSFER_COMPLETED,
                transfer_id=transfer_id,
                payload={"size": source.size, "already_complete": True},
            )
        )
        record_billing_event(
            direction="download",
            bytes_total=source.size,
            resource_url=source.final_url,
            transfer_id=transfer_id,
        )
        return 0

    _print_plan(source, actual_chunk_size, lanes, lane_reason, pending_chunks, manifest)
    if resumed and completed_bytes:
        print(
            f"resuming verified partial download: "
            f"{completed_bytes / 1e6:.1f} MB already done"
        )
    if standby_lanes:
        labels = ", ".join(lane.label for lane in standby_lanes)
        print(f"standby direct takeover armed: {labels}")

    relay_crypto_policy = relay_crypto_policy_from_env()
    relay_ctx = RelayFetchContext(
        relay_crypto_policy != "off",
        required=relay_crypto_policy == "required",
    )
    return await _run_transfer(
        probe, tmp, manifest_path, manifest, lanes, source, secret,
        pending_chunks, completed_bytes, max_chunk_attempts, output, coordinator,
        transfer_id=transfer_id,
        planning_result=planning_result,
        standby_lanes=standby_lanes,
        standby_plan_lanes=standby_plan_lanes,
        priors=priors,
        write_receipt=write_receipt,
        relay_ctx=relay_ctx,
        expected_sha256=expected_sha256,
        overwrite=force,
    )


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
    *,
    allow_fast_direct_skip: bool = True,
    use_planner: bool = False,
    peer_registry: PeerRegistry | None = None,
    http_client: httpx.AsyncClient | None = None,
    write_receipt: bool = False,
    expected_sha256: str | None = None,
) -> int:
    """Top-level download entrypoint. Returns a process exit code.

    ``use_planner`` opts into the v2 completion-time planner. When False,
    behavior matches v1 except that configured LAN peers are added to the
    helper pool (still safe because a peer speaks the helper protocol).

    ``peer_registry`` defaults to :meth:`PeerRegistry.from_defaults`, which
    merges env (``SLIPSTREAM_PEERS``) and config (``~/.slipstream/peers.json``).

    ``http_client`` is optional and exists for deterministic integration tests.
    When provided, it must be configured (e.g. ``httpx.ASGITransport``); the
    caller owns the client lifecycle — :func:`download` does not close it.
    """
    if output.exists() and not force:
        print(f"error: {output} already exists; pass --force to overwrite", file=sys.stderr)
        return 2

    lease = TransferLease(part_path_for(output))
    try:
        lease.acquire()
    except TransferLeaseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    limits = httpx.Limits(max_connections=200, max_keepalive_connections=100)
    try:
        if http_client is not None:
            return await _download_ranged(
                http_client,
                url,
                output,
                coordinator,
                secret,
                force,
                mode,
                resume,
                max_helpers,
                chunk_size,
                probe_bytes,
                skip_probe,
                force_probe,
                allow_fast_direct_skip,
                max_chunk_attempts,
                use_planner=use_planner,
                peer_registry=peer_registry,
                write_receipt=write_receipt,
                expected_sha256=expected_sha256,
            )
        async with httpx.AsyncClient(
            limits=limits, follow_redirects=True, timeout=30.0
        ) as probe:
            return await _download_ranged(
                probe,
                url,
                output,
                coordinator,
                secret,
                force,
                mode,
                resume,
                max_helpers,
                chunk_size,
                probe_bytes,
                skip_probe,
                force_probe,
                allow_fast_direct_skip,
                max_chunk_attempts,
                use_planner=use_planner,
                peer_registry=peer_registry,
                write_receipt=write_receipt,
                expected_sha256=expected_sha256,
            )
    finally:
        lease.release()


def _direct_probe_bytes_for_size(size: int, requested: int) -> int:
    """Use a larger direct probe when startup dominates tiny samples.

    A 256 KiB range can badly under-measure high-RTT direct paths on multi-GB
    files because it mostly observes TCP slow start. The larger probe is still
    cheap relative to the transfer and only applies to the direct path; remote
    helper probes stay small so a weak helper cannot add minutes of setup.
    """
    requested = max(1, requested)
    if size >= HUGE_DIRECT_PROBE_THRESHOLD:
        return max(requested, HUGE_DIRECT_PROBE_BYTES)
    if size >= LARGE_DIRECT_PROBE_THRESHOLD:
        return max(requested, LARGE_DIRECT_PROBE_BYTES)
    return requested


def _helper_probe_bytes_for_size(size: int, requested: int) -> int:
    """Use a slightly larger helper probe when a transfer is large enough.

    Helper probes need to stay cheap because they run once per helper. For
    GB-class downloads, a 256 KiB sample can still be mostly startup behavior,
    so raise the floor modestly instead of treating it like a full direct
    path probe.
    """
    requested = max(1, requested)
    if size >= HUGE_HELPER_PROBE_THRESHOLD:
        return max(requested, HUGE_HELPER_PROBE_BYTES)
    if size >= LARGE_HELPER_PROBE_THRESHOLD:
        return max(requested, LARGE_HELPER_PROBE_BYTES)
    return requested


def _force_helper_probe_for_size(mode: str, size: int, force_probe: bool) -> bool:
    """Return whether helper selection should measure the destination path."""
    if force_probe or mode == "auto":
        return True
    return mode in {"helpers", "hybrid"} and size >= LARGE_HELPER_PROBE_THRESHOLD


def _print_plan(
    source: SourceInfo,
    chunk_size: int,
    lanes: list[Lane],
    lane_reason: str,
    pending: list[RangeChunk],
    manifest: dict,
) -> None:
    mb = source.size / 1e6
    chunk_mb = chunk_size / 1e6
    lane_labels = ", ".join(lane.label for lane in lanes)
    total = len(manifest["chunks"])
    plural = "s" if total != 1 else ""
    print(
        f"downloading {mb:.1f} MB via {lane_labels} ({lane_reason}) "
        f"using {len(pending)} pending / {total} total chunk{plural} "
        f"of up to {chunk_mb:.1f} MB"
    )


async def _run_transfer(
    client: httpx.AsyncClient,
    tmp: Path,
    manifest_path: Path,
    manifest: dict,
    lanes: list[Lane],
    source: SourceInfo,
    secret: str,
    pending_chunks: list[RangeChunk],
    completed_bytes: int,
    max_chunk_attempts: int,
    output: Path,
    coordinator: str,
    *,
    transfer_id: str | None = None,
    planning_result: PlanningResult | None = None,
    standby_lanes: list[Lane] | None = None,
    standby_plan_lanes: tuple[LaneCapability, ...] = (),
    priors: PriorsStore | None = None,
    write_receipt: bool = False,
    relay_ctx: RelayFetchContext | None = None,
    expected_sha256: str | None = None,
    overwrite: bool = False,
) -> int:
    try:
        part_handle = open_private_binary(tmp, "r+b")
    except OSError as exc:
        print(f"error: could not open partial output {tmp}: {exc}", file=sys.stderr)
        return 2
    fd = part_handle.fileno()
    transfer_lanes = [*lanes, *(standby_lanes or [])]
    replan_plan_lanes: tuple[LaneCapability, ...] = ()
    if planning_result is not None:
        replan_plan_lanes = (
            *planning_result.chosen.plan.lanes,
            *standby_plan_lanes,
        )
    replan_stop: asyncio.Event | None = None
    replan_task: asyncio.Task | None = None
    if planning_result is not None and transfer_id is not None:
        replan_stop = asyncio.Event()
        replan_task = asyncio.create_task(
            live_replan_task(
                transfer_id=transfer_id,
                engine_lanes=transfer_lanes,
                plan_lanes=replan_plan_lanes,
                stop_event=replan_stop,
                chunk_size_bytes=int(manifest.get("chunk_size") or 0) or None,
            )
        )
    try:
        with tqdm(
            total=source.size, initial=completed_bytes,
            unit="B", unit_scale=True, unit_divisor=1024,
        ) as progress:
            t_wall0 = time.perf_counter()
            fatal_errors, warnings = await run_chunk_queue(
                client, transfer_lanes, source.final_url, fd, secret, progress,
                pending_chunks, max_chunk_attempts, manifest, manifest_path,
                source_size=source.size,
                source_etag=source.etag,
                source_last_modified=source.last_modified,
                relay_ctx=relay_ctx,
            )
            wall_s = time.perf_counter() - t_wall0
            if fatal_errors:
                print("\nerror: download did not complete", file=sys.stderr)
                for err in fatal_errors[-8:]:
                    print(f"  - {err}", file=sys.stderr)
                if warnings:
                    # Phase 2.7.3: on fatal exits show the per-lane warnings
                    # too; otherwise the user has no way to see *why* the
                    # helpers failed (401? 502? connection reset?).
                    print("  --- lane errors leading up to failure ---", file=sys.stderr)
                    for w in warnings[-8:]:
                        print(f"  - {w}", file=sys.stderr)
                print(f"partial state kept for resume: {tmp}", file=sys.stderr)
                await report_helper_outcomes(
                    client, coordinator, source.final_url, transfer_lanes
                )
                if transfer_id:
                    get_emitter().emit(
                        Event(
                            kind=EventKind.TRANSFER_FAILED,
                            transfer_id=transfer_id,
                            payload={"errors": fatal_errors[-8:]},
                        )
                    )
                return 1
            if warnings:
                print(f"completed with {len(warnings)} recovered lane error(s)")
    finally:
        if replan_stop is not None:
            replan_stop.set()
        if replan_task is not None:
            try:
                await asyncio.wait_for(replan_task, timeout=1.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                replan_task.cancel()
        part_handle.close()

    if expected_sha256:
        actual_sha256 = hash_file(tmp)
        if actual_sha256 != expected_sha256:
            tmp.unlink(missing_ok=True)
            manifest_path.unlink(missing_ok=True)
            print(
                f"error: downloaded SHA-256 mismatch: expected {expected_sha256}, "
                f"got {actual_sha256}; partial state discarded",
                file=sys.stderr,
            )
            if transfer_id:
                get_emitter().emit(
                    Event(
                        kind=EventKind.TRANSFER_FAILED,
                        transfer_id=transfer_id,
                        payload={"error": "whole-file SHA-256 mismatch"},
                    )
                )
            return 1

    if not _commit_completed_download(tmp, output, overwrite=overwrite):
        return 2
    manifest_path.unlink(missing_ok=True)
    for lane in transfer_lanes:
        if lane.bytes_done:
            mbps = lane.measured_mbps
            cache_note = f", {lane.cache_hits} cache hit(s)" if lane.cache_hits else ""
            print(
                f"lane {lane.label}: {lane.chunks_done} chunk(s), "
                f"{lane.bytes_done / 1e6:.1f} MB, {mbps:.1f} Mbps{cache_note}"
            )

    if planning_result is not None and priors is not None:
        update_priors_from_lanes(
            priors, source.final_url, transfer_lanes, replan_plan_lanes
        )
    await report_helper_outcomes(client, coordinator, source.final_url, transfer_lanes)
    planner_expected = (
        planning_result.chosen.expected_seconds
        if planning_result is not None and planning_result.chosen.expected_seconds != float("inf")
        else None
    )
    bytes_this_run = sum(lane.bytes_done for lane in transfer_lanes)
    effective_mbps = _effective_transfer_mbps(bytes_this_run, wall_s)
    device = build_device_context()
    downlink_cap_mbps = device.downlink_cap_mbps
    downlink_utilization = (
        effective_mbps / downlink_cap_mbps
        if downlink_cap_mbps and downlink_cap_mbps > 0
        else None
    )
    if write_receipt:
        receipt_path = write_download_receipt(
            output,
            source.final_url,
            size=source.size,
            wall_time_s=wall_s,
            lanes=transfer_lanes,
            planner_expected_seconds=planner_expected,
        )
        print(f"receipt: {receipt_path}")
    _payload: dict = {
        "size": source.size,
        "wall_time_s": round(wall_s, 3),
        "bytes_transferred_this_run": bytes_this_run,
        "effective_mbps": round(effective_mbps, 3),
        "lanes": [
            {
                "label": lane.label,
                "bytes_done": lane.bytes_done,
                "elapsed_s": lane.elapsed_s,
                "mbps": lane.measured_mbps,
                "errors": lane.errors,
                "retired": not lane.active,
            }
            for lane in transfer_lanes
        ],
    }
    if planning_result is not None:
        est = planning_result.chosen.expected_seconds
        if est != float("inf"):
            _payload["planner_expected_seconds"] = est
    if downlink_cap_mbps and downlink_cap_mbps > 0:
        _payload["downlink_cap_mbps"] = downlink_cap_mbps
        _payload["downlink_utilization"] = round(downlink_utilization or 0.0, 4)
    time_line = f"completed in {wall_s:.1f}s wall-clock (data transfer)"
    if planning_result is not None:
        est = planning_result.chosen.expected_seconds
        if est != float("inf"):
            time_line += f"; planner expected completion estimate ~{est:.1f}s"
    print(time_line)
    print(
        f"effective throughput: {effective_mbps:.1f} Mbps"
        f"{_downlink_cap_line(effective_mbps, downlink_cap_mbps)}"
    )
    if transfer_id:
        get_emitter().emit(
            Event(
                kind=EventKind.TRANSFER_COMPLETED,
                transfer_id=transfer_id,
                payload=_payload,
            )
        )
    print(f"done: {output} ({source.size} bytes)")
    record_billing_event(
        direction="download",
        bytes_total=source.size,
        resource_url=source.final_url,
        transfer_id=transfer_id,
    )
    return 0


def _effective_transfer_mbps(bytes_done: int, elapsed_s: float) -> float:
    if bytes_done <= 0 or elapsed_s <= 0:
        return 0.0
    return bytes_done * 8 / elapsed_s / 1e6


def _downlink_cap_line(effective_mbps: float, downlink_cap_mbps: float | None) -> str:
    if not downlink_cap_mbps or downlink_cap_mbps <= 0:
        return ""
    utilization = max(0.0, effective_mbps / downlink_cap_mbps)
    return f" ({utilization:.0%} of configured downlink cap {downlink_cap_mbps:.0f} Mbps)"


def _best_direct_probe_for_skip(
    direct_probe: DirectProbe | None,
    extra_direct_probes: list[DirectProbe],
) -> DirectProbe | None:
    """Strongest direct signal for auto-mode helper skip (multi-WAN aware)."""
    candidates = [p for p in [direct_probe, *extra_direct_probes] if p is not None and p.ok]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.probe_mbps)


def _auto_skip_helpers_reason(
    mode: str,
    size: int,
    direct_probe: DirectProbe | None,
    priors: PriorsStore | None = None,
    destination_url: str | None = None,
) -> str:
    """Return a short reason to skip helper discovery, or "" to proceed.

    Only fires in ``auto`` mode. Refuses to shortcut when the user has
    explicitly asked for ``helpers`` or ``hybrid`` - they are saying "I know
    what I want" - or when the direct path didn't measure well enough for
    us to have an opinion.

    Phase 2.4/2.11: a prior can lift a pessimistic direct probe, but the lift
    is bounded against the current probe so stale route history does not
    suppress helper discovery after the path materially changes.
    """
    if mode != "auto":
        return ""
    if not direct_probe or not direct_probe.ok or direct_probe.probe_mbps <= 0:
        return ""

    direct_lane = direct_lane_from_probe(direct_probe)
    effective_mbps = (
        direct_lane.throughput_mbps
        if direct_lane is not None and direct_lane.throughput_mbps is not None
        else direct_probe.probe_mbps
    )
    ramp_note = (
        " (ramp-adjusted probe)"
        if effective_mbps > direct_probe.probe_mbps * 1.25
        else ""
    )
    prior_note = ""
    if priors is not None and destination_url:
        prior = priors.get(destination_url, "direct")
        if prior is not None and prior.trials >= 1 and prior.mbps > 0:
            prior_mbps = prior.mbps * PRIOR_DISCOUNT
            prior_mbps = min(prior_mbps, effective_mbps * PRIOR_MAX_LIFT_FACTOR)
            if prior_mbps > effective_mbps:
                effective_mbps = prior_mbps
                ramp_note = ""
                prior_note = f" (via bounded prior {prior.mbps:.0f} Mbps)"

    if size <= SKIP_HELPERS_FILE_SIZE_CEILING and effective_mbps >= SKIP_HELPERS_DIRECT_MBPS_FLOOR:
        return (
            f"direct {effective_mbps:.0f} Mbps{prior_note or ramp_note} is already fast "
            f"and file is {size / 1e6:.0f} MB (< {SKIP_HELPERS_FILE_SIZE_CEILING // (1024 * 1024)} MB)"
        )
    return ""


async def _probe_peers(
    client: httpx.AsyncClient,
    registry: PeerRegistry,
    source_url: str,
    source_size: int,
    probe_bytes: int,
) -> list[HelperProbe]:
    """Probe all registered LAN peers and report successes.

    Each successful peer is shaped as a :class:`HelperProbe` so the rest of
    the engine/planner can treat it polymorphically with remote helpers.
    Failures are logged to stderr and dropped (malleability: no crash).
    """
    probes: list[HelperProbe] = []
    for cred in registry.peers():
        if require_https_helpers() and urlparse(cred.url).scheme != "https":
            print(
                f"warning: peer {cred.url} rejected by strict HTTPS policy",
                file=sys.stderr,
            )
            continue
        result = await probe_peer(client, cred, source_url, source_size, probe_bytes)
        if result.ok:
            print(
                f"peer {result.name}: leg_a {result.leg_a_mbps:.1f} Mbps, "
                f"leg_b {result.leg_b_mbps:.1f} Mbps, "
                f"effective {result.effective_mbps:.1f} Mbps"
            )
            probes.append(result.to_helper_probe())
        else:
            print(f"warning: peer {cred.url} unavailable: {result.error}", file=sys.stderr)
    return probes


# Re-export helpers frequently used by tests.
__all__ = [
    "download",
    "download_direct_whole",
    "fetch_range_once",
    "make_manifest",
    "run_chunk_queue",
]
