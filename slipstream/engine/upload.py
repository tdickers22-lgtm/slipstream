"""Upload engine: direct PUT and chunked Content-Range uploads through lanes."""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx
from tqdm import tqdm

from ..billing import record_billing_event
from ..chunking import build_chunks, choose_chunk_size
from ..constants import FETCH_TIMEOUT, STREAM_CHUNK_SIZE
from ..errors import UploadError
from ..manifests.upload import mark_upload_chunk_done, prepare_upload_resume_state
from ..manifests.receipts import write_upload_receipt
from ..models import HelperProbe, Lane, RangeChunk
from ..planner import PlanningResult, TransferIntent
from ..planner.core import plan_upload
from ..planner.models import Direction
from ..peers import PeerRegistry
from ..probes.upload import (
    probe_direct_upload_target,
    probe_upload_helper,
    probe_upload_target,
    select_upload_helpers,
)
from ..scoring import choose_upload_lanes
from ..telemetry import Event, EventKind, get_emitter
from ..utils import encode_header_values, hash_file_range, parse_headers
from .planner_glue import (
    build_device_context,
    default_priors,
    emit_plan_selected,
    live_replan_task,
    new_transfer_id,
    plan_to_engine_lanes,
    report_helper_outcomes,
    update_priors_from_lanes,
)


async def iter_file_range(path: Path, start: int, end: int, progress: tqdm):
    """Async generator yielding slices of ``[start, end]`` from ``path``."""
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


async def upload_single_put(
    client: httpx.AsyncClient,
    file_path: Path,
    target_url: str,
    headers: dict[str, str],
    content_type: str,
    *,
    write_receipt: bool = False,
) -> int:
    """Fallback: one single streaming PUT for generic upload targets."""
    size = file_path.stat().st_size
    put_headers = {**headers, "Content-Type": content_type, "Content-Length": str(size)}
    sent = 0
    progress: tqdm | None = None
    try:
        with tqdm(total=size, unit="B", unit_scale=True, unit_divisor=1024) as bar:
            progress = bar

            async def body():
                nonlocal sent
                with open(file_path, "rb") as f:
                    while True:
                        data = f.read(STREAM_CHUNK_SIZE)
                        if not data:
                            break
                        sent += len(data)
                        bar.update(len(data))
                        yield data
                        await asyncio.sleep(0)

            t_wall0 = time.perf_counter()
            r = await client.put(target_url, headers=put_headers, content=body(), timeout=FETCH_TIMEOUT)
            wall_s = time.perf_counter() - t_wall0
            if r.status_code < 200 or r.status_code >= 300:
                raise UploadError(f"target returned HTTP {r.status_code}: {r.text[:512]}")
    except (httpx.HTTPError, UploadError, OSError) as e:
        if sent and progress is not None:
            progress.update(-sent)
        print(f"\nerror: direct upload failed: {e}", file=sys.stderr)
        return 1
    if write_receipt:
        receipt_path = write_upload_receipt(
            file_path,
            target_url,
            size=size,
            wall_time_s=wall_s,
            lanes=[Lane(kind="direct", label="direct", bytes_done=size, elapsed_s=wall_s)],
        )
        print(f"receipt: {receipt_path}")
    print(
        f"completed in {wall_s:.1f}s wall-clock (direct single PUT)\n"
        f"uploaded: {file_path} -> {target_url} ({size} bytes, direct single PUT)"
    )
    return 0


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
    """Send a single chunk through ``lane``. Returns the chunk SHA-256."""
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

    request_url, params, headers = _upload_request(
        lane, target_url, file_size, chunk, sha256, target_headers,
        target_header_values, content_type, secret,
    )

    try:
        r = await client.put(
            request_url, params=params, headers=headers, content=body(), timeout=FETCH_TIMEOUT,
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


def _upload_request(
    lane: Lane,
    target_url: str,
    file_size: int,
    chunk: RangeChunk,
    sha256: str,
    target_headers: dict[str, str],
    target_header_values: list[str],
    content_type: str,
    secret: str,
) -> tuple[str, list[tuple[str, str]], dict[str, str]]:
    if lane.kind in ("helper", "peer"):
        if not lane.helper_url:
            raise UploadError(f"{lane.kind} lane has no helper URL")
        params: list[tuple[str, str]] = [
            ("url", target_url),
            ("start", str(chunk.start)),
            ("end", str(chunk.end)),
            ("size", str(file_size)),
            ("sha256", sha256),
            ("content_type", content_type),
        ]
        lane_secret = lane.auth_secret if lane.auth_secret is not None else secret
        headers = {"Authorization": f"Bearer {lane_secret}"} if lane_secret else {}
        if target_header_values:
            headers["X-Slipstream-Target-Headers"] = encode_header_values(target_header_values)
        return f"{lane.helper_url.rstrip('/')}/upload", params, headers

    headers = {
        **target_headers,
        "Content-Type": content_type,
        "Content-Length": str(chunk.size),
        "Content-Range": f"bytes {chunk.start}-{chunk.end}/{file_size}",
        "X-Slipstream-Chunk-SHA256": sha256,
    }
    return target_url, [], headers


async def _upload_worker(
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
        if not lane.active:
            return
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
            sha256 = await upload_chunk_once(
                client, lane, file_path, target_url, file_size, chunk,
                target_headers, target_header_values, content_type, secret, progress,
            )
            elapsed = time.perf_counter() - t0
            lane.chunks_done += 1
            lane.bytes_done += chunk.size
            lane.elapsed_s += elapsed
            await mark_upload_chunk_done(
                manifest, manifest_path, manifest_lock, chunk, sha256, lane
            )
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
    *,
    transfer_id: str | None = None,
    planning_result: PlanningResult | None = None,
) -> tuple[list[str], list[str]]:
    """Run the upload chunk queue across all upload lanes."""
    queue: asyncio.Queue[RangeChunk] = asyncio.Queue()
    for chunk in chunks:
        queue.put_nowait(chunk)

    stop_event = asyncio.Event()
    replan_stop: asyncio.Event | None = None
    replan_task: asyncio.Task | None = None
    if planning_result is not None and transfer_id is not None:
        replan_stop = asyncio.Event()
        replan_task = asyncio.create_task(
            live_replan_task(
                transfer_id=transfer_id,
                engine_lanes=lanes,
                plan_lanes=planning_result.chosen.plan.lanes,
                stop_event=replan_stop,
                chunk_size_bytes=chunks[0].size if chunks else None,
            )
        )
    warnings: list[str] = []
    fatal_errors: list[str] = []
    manifest_lock = asyncio.Lock()
    tasks = [
        asyncio.create_task(
            _upload_worker(
                client, lane, file_path, target_url, file_size, target_headers,
                target_header_values, content_type, secret, progress, queue,
                stop_event, warnings, fatal_errors, max_chunk_attempts, manifest,
                manifest_path, manifest_lock,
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
        if replan_stop is not None:
            replan_stop.set()
        if replan_task is not None:
            try:
                await asyncio.wait_for(replan_task, timeout=1.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                replan_task.cancel()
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
    *,
    use_planner: bool = False,
    http_client: httpx.AsyncClient | None = None,
    write_receipt: bool = False,
    peer_registry: PeerRegistry | None = None,
) -> int:
    """Top-level upload entrypoint. Returns a process exit code.

    ``use_planner`` opts into the v2 completion-time planner (uplink-aware
    steady-state clamping when ``SLIPSTREAM_UPLINK_CAP_MBPS`` is set).

    ``http_client`` is optional for deterministic integration tests; the
    caller owns the client lifecycle when provided.
    """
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

    async def _with_client(client: httpx.AsyncClient) -> int:
        if upload_protocol == "single-put":
            if mode != "direct":
                print("warning: single-put upload uses direct mode only", file=sys.stderr)
            return await upload_single_put(
                client,
                file_path,
                target_url,
                target_headers,
                content_type,
                write_receipt=write_receipt,
            )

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
            return await upload_single_put(
                client,
                file_path,
                target_url,
                target_headers,
                content_type,
                write_receipt=write_receipt,
            )
        if upload_protocol == "content-range" and not supports_chunks:
            print(
                "warning: target did not advertise chunked upload support; forcing Content-Range PUT",
                file=sys.stderr,
            )

        selected = await _gather_upload_helpers(
            client,
            coordinator,
            target_url,
            secret,
            mode,
            max_helpers,
            probe_bytes,
            peer_registry=peer_registry,
        )
        if selected is None:
            return 2

        direct_upload_probe = None
        if use_planner and mode != "helpers":
            direct_upload_probe = await probe_direct_upload_target(
                client, target_url, target_headers, probe_bytes
            )
            if direct_upload_probe.ok:
                print(
                    f"direct upload probe: "
                    f"{direct_upload_probe.probe_mbps:.1f} Mbps"
                )

        priors = default_priors() if use_planner else None
        planning_result: PlanningResult | None = None
        lanes: list[Lane]
        lane_reason: str
        transfer_id = new_transfer_id()

        if use_planner:
            intent = TransferIntent(
                direction=Direction.UPLOAD,
                source_url=target_url,
                target=str(file_path),
                size_hint=file_size,
                mode=mode,
                max_helpers=max_helpers,
                chunk_size=chunk_size,
            )
            planning_result = plan_upload(
                intent,
                selected,
                direct_probe=direct_upload_probe,
                device=build_device_context(),
                priors=priors,
            )
            lanes = plan_to_engine_lanes(planning_result.chosen.plan)
            lane_reason = f"planner: {planning_result.chosen.plan.rationale}"
            if (
                not lanes
                or planning_result.chosen.expected_seconds == float("inf")
            ):
                planning_result = None
                lanes, lane_reason = choose_upload_lanes(mode, file_size, selected)
                lane_reason = f"{lane_reason} (planner fallback)"
            else:
                print(f"planner horizon: {planning_result.horizon}")
                print(
                    f"planner expected completion estimate: "
                    f"{planning_result.chosen.expected_seconds:.1f}s "
                    f"transfer + finalize (excludes setup probes already paid) "
                    f"- plan: {planning_result.chosen.plan.rationale}"
                )
        else:
            lanes, lane_reason = choose_upload_lanes(mode, file_size, selected)

        if not lanes:
            print("error: no usable upload lane", file=sys.stderr)
            return 2

        get_emitter().emit(
            Event(
                kind=EventKind.TRANSFER_STARTED,
                transfer_id=transfer_id,
                payload={
                    "url": target_url,
                    "size": file_size,
                    "mode": mode,
                    "planner": use_planner and planning_result is not None,
                },
            )
        )
        if use_planner and planning_result is not None:
            emit_plan_selected(transfer_id, planning_result)

        fastest_probe = max((lane.probe_mbps for lane in lanes), default=0.0)
        actual_chunk_size = choose_chunk_size(file_size, len(lanes), chunk_size, fastest_probe)
        chunks = build_chunks(file_size, actual_chunk_size)
        manifest_path, manifest, pending_chunks, completed_bytes, resumed = prepare_upload_resume_state(
            file_path, target_url, actual_chunk_size, chunks, force, resume,
        )
        if not pending_chunks:
            manifest_path.unlink(missing_ok=True)
            print(
                f"upload already complete according to verified manifest: "
                f"{file_path} -> {target_url}"
            )
            if write_receipt:
                receipt_path = write_upload_receipt(
                    file_path,
                    target_url,
                    size=file_size,
                    wall_time_s=0.0,
                    lanes=[],
                    planner_expected_seconds=None,
                )
                print(f"receipt: {receipt_path}")
            get_emitter().emit(
                Event(
                    kind=EventKind.TRANSFER_COMPLETED,
                    transfer_id=transfer_id,
                    payload={
                        "size": file_size,
                        "wall_time_s": 0.0,
                        "already_complete": True,
                    },
                )
            )
            record_billing_event(
                direction="upload",
                bytes_total=file_size,
                resource_url=target_url,
                transfer_id=transfer_id,
            )
            return 0

        lane_labels = ", ".join(lane.label for lane in lanes)
        total = len(manifest["chunks"])
        plural = "s" if total != 1 else ""
        print(
            f"uploading {file_size / 1e6:.1f} MB via {lane_labels} ({lane_reason}) "
            f"using {len(pending_chunks)} pending / {total} total chunk{plural}"
        )
        if resumed and completed_bytes:
            print(f"resuming upload manifest: {completed_bytes / 1e6:.1f} MB already marked done")

        with tqdm(
            total=file_size, initial=completed_bytes,
            unit="B", unit_scale=True, unit_divisor=1024,
        ) as progress:
            t_wall0 = time.perf_counter()
            fatal_errors, warnings = await run_upload_queue(
                client, lanes, file_path, target_url, file_size, target_headers,
                target_header_values, content_type, secret, progress, pending_chunks,
                max_chunk_attempts, manifest, manifest_path,
                transfer_id=transfer_id,
                planning_result=planning_result,
            )
            wall_s = time.perf_counter() - t_wall0
        if fatal_errors:
            print("\nerror: upload did not complete", file=sys.stderr)
            for err in fatal_errors[-8:]:
                print(f"  - {err}", file=sys.stderr)
            print(f"upload manifest kept for resume: {manifest_path}", file=sys.stderr)
            await report_helper_outcomes(client, coordinator, target_url, lanes)
            get_emitter().emit(
                Event(
                    kind=EventKind.TRANSFER_FAILED,
                    transfer_id=transfer_id,
                    payload={"errors": fatal_errors[-8:]},
                )
            )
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
        if planning_result is not None and priors is not None:
            update_priors_from_lanes(
                priors, target_url, lanes, planning_result.chosen.plan.lanes
            )
        await report_helper_outcomes(client, coordinator, target_url, lanes)
        planner_expected = (
            planning_result.chosen.expected_seconds
            if planning_result is not None and planning_result.chosen.expected_seconds != float("inf")
            else None
        )
        if write_receipt:
            receipt_path = write_upload_receipt(
                file_path,
                target_url,
                size=file_size,
                wall_time_s=wall_s,
                lanes=lanes,
                planner_expected_seconds=planner_expected,
            )
            print(f"receipt: {receipt_path}")
        up_payload: dict = {
            "size": file_size,
            "wall_time_s": round(wall_s, 3),
            "lanes": [
                {
                    "label": lane.label,
                    "bytes_done": lane.bytes_done,
                    "elapsed_s": lane.elapsed_s,
                    "mbps": (
                        lane.bytes_done * 8 / lane.elapsed_s / 1e6
                        if lane.elapsed_s > 0
                        else 0.0
                    ),
                    "errors": lane.errors,
                    "retired": not lane.active,
                }
                for lane in lanes
            ],
        }
        if planning_result is not None:
            est = planning_result.chosen.expected_seconds
            if est != float("inf"):
                up_payload["planner_expected_seconds"] = est
        time_line = f"completed in {wall_s:.1f}s wall-clock (data transfer)"
        if planning_result is not None:
            est = planning_result.chosen.expected_seconds
            if est != float("inf"):
                time_line += f"; planner expected completion estimate ~{est:.1f}s"
        print(time_line)
        get_emitter().emit(
            Event(
                kind=EventKind.TRANSFER_COMPLETED,
                transfer_id=transfer_id,
                payload=up_payload,
            )
        )
        print(f"uploaded: {file_path} -> {target_url} ({file_size} bytes)")
        record_billing_event(
            direction="upload",
            bytes_total=file_size,
            resource_url=target_url,
            transfer_id=transfer_id,
        )
        return 0

    if http_client is not None:
        return await _with_client(http_client)
    async with httpx.AsyncClient(limits=limits, follow_redirects=True, timeout=30.0) as client:
        return await _with_client(client)


async def _gather_upload_helpers(
    client: httpx.AsyncClient,
    coordinator: str,
    target_url: str,
    secret: str,
    mode: str,
    max_helpers: int,
    probe_bytes: int,
    *,
    peer_registry: PeerRegistry | None = None,
) -> list[HelperProbe] | None:
    """Fetch + probe upload helpers. Returns [] for direct-only, or None on fatal."""
    if mode == "direct":
        return []

    peers = peer_registry.peers() if peer_registry else []
    try:
        r = await client.get(
            f"{coordinator.rstrip('/')}/helpers", params={"destination": target_url}
        )
        r.raise_for_status()
        helpers = r.json().get("helpers", [])
        if not isinstance(helpers, list):
            raise ValueError("coordinator response did not include a helper list")
    except (httpx.HTTPError, ValueError) as e:
        if mode == "helpers" and not peers:
            print(f"error: coordinator query failed: {e}", file=sys.stderr)
            return None
        if peers:
            print(f"warning: coordinator unavailable; using configured peers: {e}", file=sys.stderr)
        else:
            print(f"warning: coordinator unavailable; using direct upload only: {e}", file=sys.stderr)
        helpers = []

    selected: list[HelperProbe] = []
    if helpers:
        selected.extend(
            await select_upload_helpers(
                client, helpers, secret, 0, probe_bytes, target_url
            )
        )
    if peers:
        plural = "s" if len(peers) != 1 else ""
        print(f"probing {len(peers)} LAN peer{plural} for upload relay")
        peer_probes = await asyncio.gather(
            *[
                probe_upload_helper(
                    client,
                    peer.url,
                    peer.secret or secret,
                    probe_bytes,
                    target_url,
                )
                for peer in peers
            ]
        )
        selected.extend(p for p in peer_probes if p.ok)

    deduped = {p.url.rstrip("/"): p for p in selected}
    selected = sorted(deduped.values(), key=lambda p: p.score, reverse=True)
    if max_helpers > 0:
        selected = selected[:max_helpers]
    if selected:
        return selected
    if mode == "helpers":
        print("error: no upload helpers or peers available", file=sys.stderr)
        return None
    return []
