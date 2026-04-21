"""Local Slipstream daemon for browser/OS transfer integrations."""

from __future__ import annotations

import asyncio
import os
import secrets
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from .client import DEFAULT_PROBE_BYTES, download, safe_filename, upload_file
from .peers.auth import DEFAULT_PATH as PEERS_FILE
from .peers.auth import PeerCredential, load_credentials, save_credentials
from .peers.discovery import advertisement_to_json, discover_peers
from .peers.registry import PeerRegistry

DEFAULT_DOWNLOAD_DIR = Path(os.environ.get("SLIPSTREAM_DOWNLOAD_DIR", "~/Downloads")).expanduser()

app = FastAPI(title="Slipstream Local Daemon", version="0.1.0")


class DownloadRequest(BaseModel):
    url: str
    output: str | None = None
    force: bool = False
    mode: str = "auto"
    max_helpers: int = 0
    chunk_size: int | None = None
    probe_bytes: int = DEFAULT_PROBE_BYTES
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


async def _run_job(job: DownloadJob, req: DownloadRequest) -> None:
    try:
        rc = await download(
            req.url,
            Path(job.output),
            os.environ.get("SLIPSTREAM_COORDINATOR", "http://localhost:8000"),
            os.environ.get("SLIPSTREAM_SECRET", ""),
            req.force,
            req.mode,
            True,
            req.max_helpers,
            req.chunk_size,
            req.probe_bytes,
            False,
            False,
            5,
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


@app.get("/downloads")
async def list_downloads():
    return {"downloads": [asdict(job) for job in jobs.values()]}


@app.get("/downloads/{job_id}")
async def get_download(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "unknown download job")
    return asdict(job)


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
        return asdict(job)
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
    return asdict(job)


def _stop_job(job_id: str, *, final_status: str) -> dict:
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "unknown download job")
    if job.status != "running":
        return asdict(job)
    task = job_tasks.get(job_id)
    if task is None:
        job.status = final_status
        job.return_code = 130 if final_status == "cancelled" else None
        job.error = final_status
        job.finished_at = time.time()
        return asdict(job)
    job.status = "pausing" if final_status == "paused" else "cancelling"
    task.cancel()
    return asdict(job)


@app.post("/downloads")
async def create_download(req: DownloadRequest):
    parsed = urlparse(req.url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(400, "url must be absolute http(s)")
    if req.mode not in {"auto", "direct", "hybrid", "helpers"}:
        raise HTTPException(400, "mode must be auto, direct, hybrid, or helpers")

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
    return asdict(job)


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
    return asdict(job)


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
