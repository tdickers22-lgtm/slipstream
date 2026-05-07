"""Local Slipstream daemon for browser/OS transfer integrations."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .client import DEFAULT_PROBE_BYTES, download, safe_filename, upload_file
from .dashboard import dashboard_html
from .manifests.download import manifest_path_for
from .manifests.upload import upload_manifest_path_for
from .peers.auth import DEFAULT_PATH as PEERS_FILE
from .peers.auth import PeerCredential, load_credentials, save_credentials
from .peers.discovery import advertisement_to_json, discover_peers
from .peers.registry import PeerRegistry
from .product import (
    DEFAULT_PRODUCT_MODEL,
    PRODUCT_MODELS,
    product_models_payload,
    resolve_download_options,
)

DEFAULT_DOWNLOAD_DIR = Path(os.environ.get("SLIPSTREAM_DOWNLOAD_DIR", "~/Downloads")).expanduser()

app = FastAPI(title="Slipstream Local Daemon", version="0.1.0")


class DownloadRequest(BaseModel):
    url: str
    output: str | None = None
    force: bool = False
    mode: str = "auto"
    product_model: str = DEFAULT_PRODUCT_MODEL
    max_helpers: int = 0
    chunk_size: int | None = None
    probe_bytes: int = DEFAULT_PROBE_BYTES
    probe_helpers: bool = False
    planner: bool = True  # v2 completion-time planner (set false for legacy v1)
    receipt: bool = False


class UploadRequest(BaseModel):
    file: str
    url: str
    force: bool = False
    mode: str = "auto"
    upload_protocol: str = "auto"
    upload_header: list[str] = []
    content_type: str = "application/octet-stream"
    max_helpers: int = 0
    chunk_size: int | None = None
    probe_bytes: int = DEFAULT_PROBE_BYTES
    planner: bool = True
    receipt: bool = False


class PeerConfigBody(BaseModel):
    """Trusted LAN peer entry (written to ``~/.slipstream/peers.json``)."""

    url: str
    secret: str = ""
    name: str = ""


@dataclass
class DownloadJob:
    id: str
    operation: str
    url: str
    output: str
    status: str
    started_at: float
    request: dict
    finished_at: float | None = None
    return_code: int | None = None
    error: str | None = None


jobs: dict[str, DownloadJob] = {}
job_tasks: dict[str, asyncio.Task] = {}


def _request_payload(req: BaseModel) -> dict:
    if hasattr(req, "model_dump"):
        return req.model_dump()
    return req.dict()


def _output_path(req: DownloadRequest) -> Path:
    if req.output:
        path = Path(req.output).expanduser()
        if not path.is_absolute():
            path = DEFAULT_DOWNLOAD_DIR / path
    else:
        path = DEFAULT_DOWNLOAD_DIR / safe_filename(req.url)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _job_payload(job: DownloadJob) -> dict:
    payload = asdict(job)
    payload["progress"] = _job_progress(job)
    if job.finished_at is not None:
        payload["duration_s"] = max(0.0, job.finished_at - job.started_at)
    else:
        payload["duration_s"] = max(0.0, time.time() - job.started_at)
    return payload


def _job_progress(job: DownloadJob) -> dict:
    manifest_path = _manifest_path_for_job(job)
    if manifest_path is not None:
        progress = _manifest_progress(manifest_path)
        if progress is not None:
            return progress

    fallback_size = _fallback_size(job)
    done_bytes = fallback_size if job.status == "done" else 0
    percent = 1.0 if job.status == "done" and fallback_size > 0 else 0.0
    return {
        "bytes_done": done_bytes,
        "bytes_total": fallback_size,
        "percent": percent,
        "chunks_done": None,
        "chunks_total": None,
        "manifest": str(manifest_path) if manifest_path else None,
    }


def _manifest_path_for_job(job: DownloadJob) -> Path | None:
    if job.operation == "download":
        return manifest_path_for(Path(job.output))
    if job.operation == "upload":
        return upload_manifest_path_for(Path(job.output), job.url)
    return None


def _manifest_progress(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        manifest = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    chunks = manifest.get("chunks")
    if not isinstance(chunks, list):
        return None
    done_bytes = 0
    done_chunks = 0
    for item in chunks:
        if not isinstance(item, dict) or item.get("status") != "done":
            continue
        try:
            done_bytes += int(item["end"]) - int(item["start"]) + 1
            done_chunks += 1
        except (KeyError, TypeError, ValueError):
            continue
    try:
        total = int(manifest.get("size") or 0)
    except (TypeError, ValueError):
        total = 0
    percent = (done_bytes / total) if total > 0 else 0.0
    return {
        "bytes_done": done_bytes,
        "bytes_total": total,
        "percent": max(0.0, min(1.0, percent)),
        "chunks_done": done_chunks,
        "chunks_total": len(chunks),
        "manifest": str(path),
    }


def _fallback_size(job: DownloadJob) -> int:
    path = Path(job.output)
    try:
        return path.stat().st_size
    except OSError:
        return 0


async def _run_job(job: DownloadJob, req: DownloadRequest) -> None:
    try:
        options = resolve_download_options(
            product_model=req.product_model,
            requested_mode=req.mode,
            requested_planner=req.planner,
            requested_max_helpers=req.max_helpers,
            requested_probe_helpers=req.probe_helpers,
        )
        rc = await download(
            req.url,
            Path(job.output),
            os.environ.get("SLIPSTREAM_COORDINATOR", "http://localhost:8000"),
            os.environ.get("SLIPSTREAM_SECRET", ""),
            req.force,
            options.mode,
            True,
            options.max_helpers,
            req.chunk_size,
            req.probe_bytes,
            False,
            options.force_probe,
            5,
            use_planner=options.planner,
            write_receipt=req.receipt,
            peer_registry=PeerRegistry.from_defaults(),
        )
        job.return_code = rc
        job.status = "done" if rc == 0 else "failed"
    except asyncio.CancelledError:
        if job.status == "pausing":
            job.return_code = None
            job.status = "paused"
            job.error = "paused"
        else:
            job.return_code = 130
            job.status = "cancelled"
            job.error = "cancelled"
    except Exception as e:  # noqa: BLE001
        job.error = str(e)
        job.status = "failed"
    finally:
        job.finished_at = time.time()
        job_tasks.pop(job.id, None)


async def _run_upload_job(job: DownloadJob, req: UploadRequest) -> None:
    try:
        rc = await upload_file(
            Path(req.file).expanduser(),
            req.url,
            os.environ.get("SLIPSTREAM_COORDINATOR", "http://localhost:8000"),
            os.environ.get("SLIPSTREAM_SECRET", ""),
            req.force,
            req.mode,
            True,
            req.max_helpers,
            req.chunk_size,
            req.probe_bytes,
            5,
            req.upload_protocol,
            req.upload_header,
            req.content_type,
            use_planner=req.planner,
            write_receipt=req.receipt,
            peer_registry=PeerRegistry.from_defaults(),
        )
        job.return_code = rc
        job.status = "done" if rc == 0 else "failed"
    except asyncio.CancelledError:
        if job.status == "pausing":
            job.return_code = None
            job.status = "paused"
            job.error = "paused"
        else:
            job.return_code = 130
            job.status = "cancelled"
            job.error = "cancelled"
    except Exception as e:  # noqa: BLE001
        job.error = str(e)
        job.status = "failed"
    finally:
        job.finished_at = time.time()
        job_tasks.pop(job.id, None)


@app.get("/health")
async def health():
    return {"status": "ok", "download_dir": str(DEFAULT_DOWNLOAD_DIR), "jobs": len(jobs)}


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    return HTMLResponse(dashboard_html())


@app.get("/ui", response_class=HTMLResponse)
async def dashboard_alias():
    return HTMLResponse(dashboard_html())


@app.get("/models")
async def list_product_models():
    return {"default": DEFAULT_PRODUCT_MODEL, "models": product_models_payload()}


@app.get("/downloads")
async def list_downloads():
    return {"downloads": [_job_payload(job) for job in jobs.values()]}


@app.get("/jobs")
async def list_jobs():
    return {"jobs": [_job_payload(job) for job in jobs.values()]}


@app.get("/downloads/{job_id}")
async def get_download(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "unknown download job")
    return _job_payload(job)


@app.get("/jobs/{job_id}")
async def get_job(job_id: str):
    return await get_download(job_id)


@app.post("/downloads/{job_id}/cancel")
async def cancel_download(job_id: str):
    return _stop_job(job_id, final_status="cancelled")


@app.post("/downloads/{job_id}/pause")
async def pause_download(job_id: str):
    return _stop_job(job_id, final_status="paused")


@app.post("/downloads/{job_id}/resume")
async def resume_download(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "unknown download job")
    if job.status != "paused":
        return _job_payload(job)
    request_payload = {**job.request, "force": False}
    job.status = "running"
    job.started_at = time.time()
    job.finished_at = None
    job.return_code = None
    job.error = None
    if job.operation == "download":
        req = DownloadRequest(**request_payload)
        job_tasks[job_id] = asyncio.create_task(_run_job(job, req))
    elif job.operation == "upload":
        req = UploadRequest(**request_payload)
        job_tasks[job_id] = asyncio.create_task(_run_upload_job(job, req))
    else:
        raise HTTPException(400, "unknown job operation")
    return _job_payload(job)


def _stop_job(job_id: str, *, final_status: str) -> dict:
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "unknown download job")
    if job.status != "running":
        return _job_payload(job)
    task = job_tasks.get(job_id)
    if task is None:
        job.status = final_status
        job.return_code = 130 if final_status == "cancelled" else None
        job.error = final_status
        job.finished_at = time.time()
        return _job_payload(job)
    job.status = "pausing" if final_status == "paused" else "cancelling"
    task.cancel()
    return _job_payload(job)


@app.post("/downloads")
async def create_download(req: DownloadRequest):
    parsed = urlparse(req.url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(400, "url must be absolute http(s)")
    if req.mode not in {"auto", "direct", "hybrid", "helpers"}:
        raise HTTPException(400, "mode must be auto, direct, hybrid, or helpers")
    if req.product_model.strip().lower() not in PRODUCT_MODELS:
        raise HTTPException(400, "unknown product_model")

    output = _output_path(req)
    job_id = secrets.token_urlsafe(12)
    job = DownloadJob(
        id=job_id,
        operation="download",
        url=req.url,
        output=str(output),
        status="running",
        started_at=time.time(),
        request=_request_payload(req),
    )
    jobs[job_id] = job
    job_tasks[job_id] = asyncio.create_task(_run_job(job, req))
    return _job_payload(job)


@app.post("/uploads")
async def create_upload(req: UploadRequest):
    parsed = urlparse(req.url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(400, "url must be absolute http(s)")
    if req.mode not in {"auto", "direct", "hybrid", "helpers"}:
        raise HTTPException(400, "mode must be auto, direct, hybrid, or helpers")
    if req.upload_protocol not in {"auto", "content-range", "single-put"}:
        raise HTTPException(400, "upload_protocol must be auto, content-range, or single-put")
    file_path = Path(req.file).expanduser()
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(400, "file must exist")

    job_id = secrets.token_urlsafe(12)
    job = DownloadJob(
        id=job_id,
        operation="upload",
        url=req.url,
        output=str(file_path),
        status="running",
        started_at=time.time(),
        request=_request_payload(req),
    )
    jobs[job_id] = job
    job_tasks[job_id] = asyncio.create_task(_run_upload_job(job, req))
    return _job_payload(job)


@app.get("/peers")
async def list_configured_peers():
    """Peers the user has approved for LAN relay (same file as CLI ``--peer``)."""
    return {"peers": [asdict(c) for c in load_credentials()], "path": str(PEERS_FILE)}


@app.get("/peers/discover")
async def discover_lan_peers(timeout_s: float = 1.0):
    """Discover LAN peer helpers that opted into UDP advertisement."""
    timeout = min(max(timeout_s, 0.1), 5.0)
    peers = await discover_peers(timeout_s=timeout)
    return {"peers": [advertisement_to_json(p) for p in peers], "timeout_s": timeout}


@app.post("/peers")
async def add_configured_peer(body: PeerConfigBody):
    parsed = urlparse(body.url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(400, "url must be absolute http(s)")
    cred = PeerCredential(url=body.url.strip(), secret=body.secret.strip(), name=body.name.strip())
    return _save_peer(cred)


@app.post("/peers/pair")
async def pair_discovered_peer(body: PeerConfigBody):
    """Verify a discovered peer helper and persist explicit user approval."""
    parsed = urlparse(body.url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(400, "url must be absolute http(s)")
    headers = {"Authorization": f"Bearer {body.secret.strip()}"} if body.secret.strip() else {}
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(f"{body.url.strip().rstrip('/')}/health", headers=headers)
            r.raise_for_status()
            health = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise HTTPException(400, f"peer health check failed: {e}") from e
    name = body.name.strip() or str(health.get("hostname") or parsed.hostname or "")
    cred = PeerCredential(url=body.url.strip(), secret=body.secret.strip(), name=name)
    result = _save_peer(cred)
    result["health"] = health
    return result


def _save_peer(cred: PeerCredential) -> dict:
    existing = {c.url: c for c in load_credentials()}
    existing[cred.url] = cred
    save_credentials(list(existing.values()))
    return {"ok": True, "path": str(PEERS_FILE), "count": len(existing)}


@app.delete("/peers")
async def remove_configured_peer(url: str):
    target = unquote(url).strip()
    creds = load_credentials()
    kept = [c for c in creds if c.url != target]
    if len(kept) == len(creds):
        raise HTTPException(404, "peer url not in list")
    save_credentials(kept)
    return {"ok": True, "removed": target, "count": len(kept)}


def run() -> None:
    import uvicorn

    port = int(os.environ.get("SLIPSTREAM_DAEMON_PORT", 8765))
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")
