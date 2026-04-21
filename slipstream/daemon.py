"""Local Slipstream daemon for browser/OS transfer integrations."""

from __future__ import annotations

import asyncio
import os
import secrets
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from .client import DEFAULT_PROBE_BYTES, download, safe_filename, upload_file
from .peers.auth import DEFAULT_PATH as PEERS_FILE
from .peers.auth import PeerCredential, load_credentials, save_credentials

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
    planner: bool = False  # opt into the v2 completion-time planner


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
    finished_at: float | None = None
    return_code: int | None = None
    error: str | None = None


jobs: dict[str, DownloadJob] = {}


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
        )
        job.return_code = rc
        job.status = "done" if rc == 0 else "failed"
    except Exception as e:  # noqa: BLE001
        job.error = str(e)
        job.status = "failed"
    finally:
        job.finished_at = time.time()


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
        )
        job.return_code = rc
        job.status = "done" if rc == 0 else "failed"
    except Exception as e:  # noqa: BLE001
        job.error = str(e)
        job.status = "failed"
    finally:
        job.finished_at = time.time()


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
    )
    jobs[job_id] = job
    asyncio.create_task(_run_job(job, req))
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
    )
    jobs[job_id] = job
    asyncio.create_task(_run_upload_job(job, req))
    return asdict(job)


@app.get("/peers")
async def list_configured_peers():
    """Peers the user has approved for LAN relay (same file as CLI ``--peer``)."""
    return {"peers": [asdict(c) for c in load_credentials()], "path": str(PEERS_FILE)}


@app.post("/peers")
async def add_configured_peer(body: PeerConfigBody):
    parsed = urlparse(body.url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(400, "url must be absolute http(s)")
    cred = PeerCredential(
        url=body.url.strip(),
        secret=body.secret.strip(),
        name=body.name.strip(),
    )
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
