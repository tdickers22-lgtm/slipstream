"""Local Slipstream daemon for browser/OS transfer integrations."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field, field_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import __version__
from .client import DEFAULT_PROBE_BYTES, download, safe_filename, upload_file
from .dashboard import dashboard_html
from .daemon_auth import daemon_token_path, load_or_create_daemon_token
from .daemon_store import DaemonJobStore, default_daemon_db_path
from .errors import DownloadError
from .manifests.download import manifest_path_for, part_path_for
from .manifests.upload import upload_manifest_path_for
from .peers.auth import DEFAULT_PATH as PEERS_FILE
from .peers.auth import (
    PeerCredential,
    load_credentials,
    normalize_peer_url,
    save_credentials,
)
from .peers.discovery import advertisement_to_json, discover_peers
from .peers.registry import PeerRegistry
from .probes.source import resolve_source
from .product import (
    DEFAULT_PRODUCT_MODEL,
    PRODUCT_MODELS,
    product_models_payload,
    resolve_download_options,
)

DEFAULT_DOWNLOAD_DIR = Path(
    os.environ.get("SLIPSTREAM_DOWNLOAD_DIR", "~/Downloads")
).expanduser()
MAX_DAEMON_HELPERS = 32
MAX_DAEMON_CHUNK_BYTES = 8 * 1024**3
MAX_DAEMON_PROBE_BYTES = 64 * 1024**2
DEFAULT_MAX_JOBS = 500
DEFAULT_JOB_RETENTION_DAYS = 30
DEFAULT_RESERVATION_TTL_SECONDS = 90
_PUBLIC_PATHS = {"/", "/ui", "/models"}
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_ACTIVE_JOB_STATUSES = {"running", "pausing", "cancelling", "reserved"}
_OUTPUT_OWNING_STATUSES = _ACTIVE_JOB_STATUSES | {"paused"}


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Initialize auth and reconcile the durable job journal."""
    global _shutting_down
    load_or_create_daemon_token()
    _initialize_job_store()
    _restore_persisted_jobs()
    _shutting_down = False
    try:
        yield
    finally:
        _shutting_down = True
        tasks = list(job_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(
    title="Slipstream Local Daemon",
    version=__version__,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=_lifespan,
)


@app.middleware("http")
async def authenticate_local_api(request: Request, call_next):
    """Require the per-user token for every stateful or sensitive endpoint."""
    origin = request.headers.get("origin")
    if origin and not _allowed_browser_origin(origin):
        return JSONResponse({"detail": "origin is not allowed"}, status_code=403)
    if request.method == "OPTIONS":
        return _preflight_response(origin)
    if request.method == "GET" and request.url.path in _PUBLIC_PATHS:
        response = await call_next(request)
        return _with_origin_header(response, origin)

    try:
        expected = load_or_create_daemon_token()
    except RuntimeError:
        return _with_origin_header(
            JSONResponse(
                {"detail": "daemon authentication unavailable"}, status_code=503
            ),
            origin,
        )
    supplied = _bearer_token(request.headers.get("authorization", ""))
    if not supplied or not secrets.compare_digest(supplied, expected):
        return _with_origin_header(
            JSONResponse(
                {"detail": "valid daemon bearer token required"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            ),
            origin,
        )
    response = await call_next(request)
    return _with_origin_header(response, origin)


def _bearer_token(header: str) -> str:
    scheme, separator, token = header.partition(" ")
    if not separator or scheme.lower() != "bearer":
        return ""
    return token.strip()


def _allowed_browser_origin(origin: str) -> bool:
    parsed = urlparse(origin)
    if parsed.scheme in {"chrome-extension", "moz-extension"}:
        return bool(parsed.hostname)
    return parsed.scheme in {"http", "https"} and parsed.hostname in _LOOPBACK_HOSTS


def _preflight_response(origin: str | None) -> Response:
    headers = {
        "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
        "Access-Control-Allow-Headers": "Authorization, Content-Type",
        "Access-Control-Max-Age": "600",
    }
    if origin:
        headers["Access-Control-Allow-Origin"] = origin
        headers["Vary"] = "Origin"
    return Response(status_code=204, headers=headers)


def _with_origin_header(response: Response, origin: str | None) -> Response:
    response.headers.setdefault("Cache-Control", "no-store")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'none'; connect-src 'self'; script-src 'unsafe-inline'; "
        "style-src 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'self'",
    )
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    if origin:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers.add_vary_header("Origin")
    return response


# Added after the authentication middleware so Host validation is the outer
# boundary and rejects DNS-rebinding requests before token-file access.
app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=["127.0.0.1", "localhost", "testserver"],
)


class DownloadRequest(BaseModel):
    url: str = Field(max_length=8192)
    output: str | None = Field(default=None, max_length=4096)
    force: bool = False
    mode: str = "auto"
    product_model: str = DEFAULT_PRODUCT_MODEL
    max_helpers: int = Field(default=0, ge=0, le=MAX_DAEMON_HELPERS, strict=True)
    chunk_size: int | None = Field(
        default=None, ge=1, le=MAX_DAEMON_CHUNK_BYTES, strict=True
    )
    probe_bytes: int = Field(
        default=DEFAULT_PROBE_BYTES, ge=1, le=MAX_DAEMON_PROBE_BYTES, strict=True
    )
    probe_helpers: bool = False
    planner: bool = True  # v2 completion-time planner (set false for legacy v1)
    receipt: bool = False
    preflight: bool = False
    expected_sha256: str | None = None

    @field_validator("expected_sha256")
    @classmethod
    def validate_expected_sha256(cls, value: str | None) -> str | None:
        if value is None:
            return None
        digest = value.strip().lower()
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise ValueError(
                "expected_sha256 must be exactly 64 hexadecimal characters"
            )
        return digest


class UploadRequest(BaseModel):
    file: str = Field(max_length=4096)
    url: str = Field(max_length=8192)
    force: bool = False
    mode: str = "auto"
    upload_protocol: str = "auto"
    upload_header: list[str] = Field(default_factory=list, max_length=64)
    content_type: str = Field(default="application/octet-stream", max_length=255)
    max_helpers: int = Field(default=0, ge=0, le=MAX_DAEMON_HELPERS, strict=True)
    chunk_size: int | None = Field(
        default=None, ge=1, le=MAX_DAEMON_CHUNK_BYTES, strict=True
    )
    probe_bytes: int = Field(
        default=DEFAULT_PROBE_BYTES, ge=1, le=MAX_DAEMON_PROBE_BYTES, strict=True
    )
    planner: bool = True
    receipt: bool = False


class PeerConfigBody(BaseModel):
    """Trusted LAN peer entry (written to ``~/.slipstream/peers.json``)."""

    url: str = Field(max_length=8192)
    secret: str = Field(default="", max_length=8192)
    name: str = Field(default="", max_length=255)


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
    expires_at: float | None = None
    recoverable: bool = True


jobs: dict[str, DownloadJob] = {}
job_tasks: dict[str, asyncio.Task] = {}
_job_store: DaemonJobStore | None = None
_shutting_down = False


def _request_payload(req: BaseModel) -> dict:
    if hasattr(req, "model_dump"):
        return req.model_dump()
    return req.dict()


def _positive_env_int(name: str, default: int, *, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


def _job_limits() -> tuple[int, float]:
    max_jobs = _positive_env_int("SLIPSTREAM_DAEMON_MAX_JOBS", DEFAULT_MAX_JOBS)
    retention_days = _positive_env_int(
        "SLIPSTREAM_DAEMON_JOB_RETENTION_DAYS", DEFAULT_JOB_RETENTION_DAYS
    )
    return max_jobs, retention_days * 24 * 60 * 60


def _reservation_ttl_seconds() -> int:
    return _positive_env_int(
        "SLIPSTREAM_DAEMON_RESERVATION_TTL_SECONDS",
        DEFAULT_RESERVATION_TTL_SECONDS,
        minimum=10,
    )


def _initialize_job_store() -> None:
    global _job_store
    path = default_daemon_db_path()
    if _job_store is None or _job_store.path != path:
        _job_store = DaemonJobStore(path)


def _stored_request_payload(request: dict) -> tuple[dict, bool]:
    """Return a secret-free request and whether it can safely be resumed."""
    payload: dict = {}
    recoverable = True
    for key, value in request.items():
        normalized = key.lower().replace("-", "_")
        if normalized in {"secret", "token", "authorization"}:
            recoverable = recoverable and not bool(value)
            continue
        if normalized in {"upload_header", "headers"}:
            recoverable = recoverable and not bool(value)
            payload[key] = []
            continue
        if normalized == "url" and isinstance(value, str):
            redacted = _redact_url(value)
            recoverable = recoverable and redacted == value
            payload[key] = redacted
            continue
        payload[key] = value
    return payload, recoverable


def _persistent_error(job: DownloadJob) -> str | None:
    if not job.error:
        return None
    if job.error in {
        "cancelled",
        "paused",
        "reservation expired",
        "reservation aborted",
        "daemon stopped; transfer can be resumed",
    }:
        return job.error
    if job.error.startswith(
        ("download failed with exit code ", "upload failed with exit code ")
    ):
        return job.error
    return "transfer failed; detailed error was not persisted"


def _persistent_job_record(job: DownloadJob) -> dict:
    request, request_recoverable = _stored_request_payload(job.request)
    return {
        "id": job.id,
        "operation": job.operation,
        "url": _redact_url(job.url),
        "output": job.output,
        "status": job.status,
        "started_at": job.started_at,
        "request": request,
        "finished_at": job.finished_at,
        "return_code": job.return_code,
        "error": _persistent_error(job),
        "expires_at": job.expires_at,
        "recoverable": job.recoverable and request_recoverable,
        "updated_at": time.time(),
    }


def _persist_job(job: DownloadJob) -> None:
    if _job_store is not None:
        _job_store.upsert(_persistent_job_record(job))


def _restore_persisted_jobs() -> None:
    if _job_store is None:
        return
    max_jobs, _ = _job_limits()
    for record in _job_store.load(limit=max_jobs):
        if record["id"] in jobs:
            continue
        job = DownloadJob(**record)
        jobs[job.id] = job
        _reconcile_recovered_job(job)
        _persist_job(job)
    _expire_reservations()
    _prune_jobs()


def _reconcile_recovered_job(job: DownloadJob) -> None:
    """Resolve process-local states against durable transfer artifacts."""
    now = time.time()
    if job.status == "reserved":
        if not job.recoverable:
            job.status = "cancelled"
            job.error = "reservation could not be recovered without credentials"
            job.return_code = 130
            job.finished_at = now
        return

    if job.status == "done" and job.operation == "download":
        if not Path(job.output).is_file():
            job.status = "failed"
            job.error = "completed output is missing after daemon restart"
            job.return_code = 1
            job.finished_at = now
        return

    if job.status == "paused":
        if not job.recoverable:
            job.status = "failed"
            job.error = "daemon restarted; credentials were not persisted"
            job.return_code = 1
            job.finished_at = now
        return

    if job.status == "cancelling":
        job.status = "cancelled"
        job.error = "cancelled"
        job.return_code = 130
        job.finished_at = now
        return

    if job.status not in {"running", "pausing"}:
        return

    job.finished_at = now
    if not job.recoverable:
        job.status = "failed"
        job.error = "daemon restarted; credentials were not persisted"
        job.return_code = 1
        return

    if job.operation == "download":
        output = Path(job.output)
        manifest = manifest_path_for(output)
        partial = part_path_for(output)
        if manifest.exists() or partial.exists():
            job.status = "paused"
            job.error = "daemon restarted; resumable download state recovered"
            job.return_code = None
            return
        if output.is_file():
            job.status = "failed"
            job.error = "daemon restarted after the output appeared; completion could not be proven"
            job.return_code = 1
            return
    elif job.operation == "upload":
        manifest = upload_manifest_path_for(Path(job.output), job.url)
        if manifest.exists():
            job.status = "paused"
            job.error = "daemon restarted; resumable upload state recovered"
            job.return_code = None
            return

    job.status = "failed"
    job.error = "daemon restarted before transfer state could be recovered"
    job.return_code = 1


def _expire_reservations() -> None:
    now = time.time()
    for job in list(jobs.values()):
        if job.status != "reserved" or job.expires_at is None or job.expires_at > now:
            continue
        job.status = "cancelled"
        job.return_code = 130
        job.error = "reservation expired"
        job.finished_at = now
        _persist_job(job)


def _prune_jobs() -> None:
    max_jobs, max_age_seconds = _job_limits()
    now = time.time()
    remove: set[str] = set()
    for job in jobs.values():
        if (
            job.status not in _ACTIVE_JOB_STATUSES
            and job.finished_at is not None
            and job.finished_at < now - max_age_seconds
        ):
            remove.add(job.id)

    overflow = max(0, len(jobs) - len(remove) - max_jobs)
    if overflow:
        candidates = sorted(
            (
                job
                for job in jobs.values()
                if job.id not in remove and job.status not in _ACTIVE_JOB_STATUSES
            ),
            key=lambda job: job.finished_at or job.started_at,
        )
        remove.update(job.id for job in candidates[:overflow])

    if _job_store is not None:
        remove.update(
            _job_store.prune(
                max_jobs=max_jobs, max_age_seconds=max_age_seconds, now=now
            )
        )
    for job_id in remove:
        if job_id not in job_tasks:
            jobs.pop(job_id, None)


def _output_path(req: DownloadRequest) -> Path:
    root = DEFAULT_DOWNLOAD_DIR.resolve()
    if req.output:
        path = Path(req.output).expanduser()
        if not path.is_absolute():
            path = root / path
    else:
        path = root / safe_filename(req.url)
    path = path.resolve(strict=False)
    allow_arbitrary = os.environ.get(
        "SLIPSTREAM_ALLOW_ARBITRARY_OUTPUTS", ""
    ).lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if not allow_arbitrary and (path == root or not path.is_relative_to(root)):
        raise HTTPException(
            400,
            f"output must be inside {root}; set SLIPSTREAM_ALLOW_ARBITRARY_OUTPUTS=1 to opt out",
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _job_payload(job: DownloadJob) -> dict:
    payload = asdict(job)
    payload["resumable"] = job.recoverable
    payload.pop("recoverable", None)
    payload["url"] = _redact_url(job.url)
    payload["request"] = _public_request_payload(job.request)
    if job.error:
        payload["error"] = job.error.replace(job.url, _redact_url(job.url))
    payload["progress"] = _job_progress(job)
    if job.finished_at is not None:
        payload["duration_s"] = max(0.0, job.finished_at - job.started_at)
    else:
        payload["duration_s"] = max(0.0, time.time() - job.started_at)
    return payload


def _public_request_payload(request: dict) -> dict:
    payload: dict = {}
    for key, value in request.items():
        normalized = key.lower().replace("-", "_")
        if normalized in {"secret", "token", "authorization"}:
            payload[key] = "<redacted>" if value else value
        elif normalized in {"upload_header", "headers"}:
            payload[key] = ["<redacted>"] if value else []
        elif normalized == "url" and isinstance(value, str):
            payload[key] = _redact_url(value)
        else:
            payload[key] = value
    return payload


def _redact_url(url: str) -> str:
    parsed = urlparse(url)
    if not parsed.hostname:
        return url
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    try:
        port = f":{parsed.port}" if parsed.port is not None else ""
    except ValueError:
        port = ""
    return parsed._replace(
        netloc=f"{host}{port}",
        query="redacted" if parsed.query else "",
        fragment="",
    ).geturl()


def _job_progress(job: DownloadJob) -> dict:
    manifest_path = _manifest_path_for_job(job)
    if manifest_path is not None:
        progress = _manifest_progress(manifest_path)
        if progress is not None:
            return progress

    fallback_size = _fallback_size(job)
    done_bytes = fallback_size if job.status == "done" else 0
    percent = 1.0 if job.status == "done" else 0.0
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
            allow_fast_direct_skip=options.allow_fast_direct_skip,
            use_planner=options.planner,
            write_receipt=req.receipt,
            peer_registry=PeerRegistry.from_defaults(),
            expected_sha256=req.expected_sha256,
        )
        job.return_code = rc
        job.status = "done" if rc == 0 else "failed"
        if rc != 0:
            job.error = f"download failed with exit code {rc}"
    except asyncio.CancelledError:
        if _shutting_down:
            job.return_code = None
            job.status = "paused"
            job.error = "daemon stopped; transfer can be resumed"
        elif job.status == "pausing":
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
        job.return_code = 1
    finally:
        job.finished_at = time.time()
        job_tasks.pop(job.id, None)
        _persist_job(job)
        _prune_jobs()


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
        if rc != 0:
            job.error = f"upload failed with exit code {rc}"
    except asyncio.CancelledError:
        if _shutting_down:
            job.return_code = None
            job.status = "paused"
            job.error = "daemon stopped; transfer can be resumed"
        elif job.status == "pausing":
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
        job.return_code = 1
    finally:
        job.finished_at = time.time()
        job_tasks.pop(job.id, None)
        _persist_job(job)
        _prune_jobs()


@app.get("/health")
async def health():
    _expire_reservations()
    _prune_jobs()
    return {
        "status": "ok",
        "download_dir": str(DEFAULT_DOWNLOAD_DIR),
        "jobs": len(jobs),
    }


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
    _expire_reservations()
    _prune_jobs()
    return {"downloads": [_job_payload(job) for job in jobs.values()]}


@app.get("/jobs")
async def list_jobs():
    _expire_reservations()
    _prune_jobs()
    return {"jobs": [_job_payload(job) for job in jobs.values()]}


@app.get("/downloads/{job_id}")
async def get_download(job_id: str):
    _expire_reservations()
    _prune_jobs()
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
    if not job.recoverable:
        raise HTTPException(
            409, "job cannot be resumed because credentials were not persisted"
        )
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
    _persist_job(job)
    return _job_payload(job)


def _stop_job(job_id: str, *, final_status: str) -> dict:
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "unknown download job")
    if job.status == "paused" and final_status == "cancelled":
        job.status = "cancelled"
        job.return_code = 130
        job.error = "cancelled"
        job.finished_at = time.time()
        _persist_job(job)
        return _job_payload(job)
    if job.status != "running":
        return _job_payload(job)
    task = job_tasks.get(job_id)
    if task is None:
        job.status = final_status
        job.return_code = 130 if final_status == "cancelled" else None
        job.error = final_status
        job.finished_at = time.time()
        _persist_job(job)
        return _job_payload(job)
    job.status = "pausing" if final_status == "paused" else "cancelling"
    _persist_job(job)
    task.cancel()
    return _job_payload(job)


def _validate_download_request(req: DownloadRequest) -> None:
    parsed = urlparse(req.url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(400, "url must be absolute http(s)")
    if req.mode not in {"auto", "direct", "hybrid", "helpers"}:
        raise HTTPException(400, "mode must be auto, direct, hybrid, or helpers")
    if req.product_model.strip().lower() not in PRODUCT_MODELS:
        raise HTTPException(400, "unknown product_model")


def _ensure_output_is_available(output: Path) -> None:
    for job in jobs.values():
        if job.output == str(output) and job.status in _OUTPUT_OWNING_STATUSES:
            raise HTTPException(409, "another daemon job already owns this output path")


def _ensure_reservable_output(output: Path, *, force: bool) -> None:
    _ensure_output_is_available(output)
    if output.is_dir():
        raise HTTPException(400, "download output cannot be a directory")
    if output.exists() and not force:
        raise HTTPException(409, "download output already exists")


def _new_download_job(
    req: DownloadRequest, output: Path, *, status: str
) -> DownloadJob:
    now = time.time()
    return DownloadJob(
        id=secrets.token_urlsafe(12),
        operation="download",
        url=req.url,
        output=str(output),
        status=status,
        started_at=now,
        request=_request_payload(req),
        expires_at=(now + _reservation_ttl_seconds() if status == "reserved" else None),
    )


def _start_download_job(job: DownloadJob, req: DownloadRequest) -> None:
    job.status = "running"
    job.started_at = time.time()
    job.finished_at = None
    job.return_code = None
    job.error = None
    job.expires_at = None
    _persist_job(job)
    job_tasks[job.id] = asyncio.create_task(_run_job(job, req))


@app.post("/downloads")
async def create_download(req: DownloadRequest):
    _validate_download_request(req)
    if req.preflight:
        await _preflight_download_url(req.url)

    output = _output_path(req)
    _ensure_reservable_output(output, force=req.force)
    job = _new_download_job(req, output, status="running")
    jobs[job.id] = job
    _start_download_job(job, req)
    _prune_jobs()
    return _job_payload(job)


@app.post("/downloads/prepare")
async def prepare_download(req: DownloadRequest):
    """Preflight and reserve an output without starting a transfer.

    Browser integrations call this before cancelling the native download, then
    commit the reservation only after Chrome confirms that cancellation.
    """
    _validate_download_request(req)
    output = _output_path(req)
    _ensure_reservable_output(output, force=req.force)
    await _preflight_download_url(req.url)
    # Recheck after network I/O so two simultaneous reservations cannot claim
    # the same path and a file created during preflight is not overwritten.
    _ensure_reservable_output(output, force=req.force)
    job = _new_download_job(req, output, status="reserved")
    jobs[job.id] = job
    _persist_job(job)
    _prune_jobs()
    return _job_payload(job)


@app.post("/downloads/{job_id}/commit")
async def commit_download(job_id: str):
    """Idempotently commit a prepared browser handoff."""
    _expire_reservations()
    job = jobs.get(job_id)
    if not job or job.operation != "download":
        raise HTTPException(404, "unknown download reservation")
    if job.status in {"running", "pausing", "paused", "done", "failed"}:
        return _job_payload(job)
    if job.status != "reserved":
        raise HTTPException(409, f"reservation is {job.status}")
    if not job.recoverable:
        raise HTTPException(409, "reservation cannot be recovered without credentials")
    try:
        req = DownloadRequest(**job.request)
    except (TypeError, ValueError) as exc:
        raise HTTPException(409, "reservation request is no longer valid") from exc
    _start_download_job(job, req)
    return _job_payload(job)


@app.delete("/downloads/{job_id}/reservation")
async def abort_download_reservation(job_id: str):
    """Release a reservation when native browser cancellation fails."""
    _expire_reservations()
    job = jobs.get(job_id)
    if not job or job.operation != "download":
        raise HTTPException(404, "unknown download reservation")
    if job.status == "cancelled" and job.error in {
        "reservation aborted",
        "reservation expired",
    }:
        return _job_payload(job)
    if job.status != "reserved":
        raise HTTPException(409, f"reservation is already {job.status}")
    job.status = "cancelled"
    job.return_code = 130
    job.error = "reservation aborted"
    job.finished_at = time.time()
    job.expires_at = None
    _persist_job(job)
    return _job_payload(job)


async def _preflight_download_url(url: str) -> None:
    """Verify the daemon can read source metadata before browser auto-cancel.

    The extension uses this to avoid canceling cookie-gated/private browser
    downloads that Slipstream cannot fetch from a bare URL.
    """
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=15.0) as client:
            await resolve_source(client, url)
    except (DownloadError, httpx.HTTPError) as e:
        raise HTTPException(400, f"source preflight failed: {e}") from e


@app.post("/uploads")
async def create_upload(req: UploadRequest):
    parsed = urlparse(req.url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(400, "url must be absolute http(s)")
    if req.mode not in {"auto", "direct", "hybrid", "helpers"}:
        raise HTTPException(400, "mode must be auto, direct, hybrid, or helpers")
    if req.upload_protocol not in {"auto", "content-range", "single-put"}:
        raise HTTPException(
            400, "upload_protocol must be auto, content-range, or single-put"
        )
    file_path = Path(req.file).expanduser().resolve(strict=False)
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(400, "file must exist")
    req.file = str(file_path)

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
    _persist_job(job)
    job_tasks[job_id] = asyncio.create_task(_run_upload_job(job, req))
    _prune_jobs()
    return _job_payload(job)


@app.get("/peers")
async def list_configured_peers():
    """Peers the user has approved for LAN relay (same file as CLI ``--peer``)."""
    return {
        "peers": [
            {
                "url": credential.url,
                "name": credential.name,
                "has_secret": bool(credential.secret),
            }
            for credential in load_credentials()
        ],
        "path": str(PEERS_FILE),
    }


@app.get("/peers/discover")
async def discover_lan_peers(timeout_s: float = Query(default=1.0, ge=0.1, le=5.0)):
    """Discover LAN peer helpers that opted into UDP advertisement."""
    peers = await discover_peers(timeout_s=timeout_s)
    return {"peers": [advertisement_to_json(p) for p in peers], "timeout_s": timeout_s}


@app.post("/peers")
async def add_configured_peer(body: PeerConfigBody):
    try:
        peer_url = normalize_peer_url(body.url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    cred = PeerCredential(
        url=peer_url, secret=body.secret.strip(), name=body.name.strip()
    )
    return _save_peer(cred)


@app.post("/peers/pair")
async def pair_discovered_peer(body: PeerConfigBody):
    """Verify a discovered peer helper and persist explicit user approval."""
    try:
        peer_url = normalize_peer_url(body.url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    parsed = urlparse(peer_url)
    headers = (
        {"Authorization": f"Bearer {body.secret.strip()}"}
        if body.secret.strip()
        else {}
    )
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            base_url = peer_url
            auth = await client.get(f"{base_url}/auth-check", headers=headers)
            auth.raise_for_status()
            auth.json()
            health_response = await client.get(f"{base_url}/health")
            health_response.raise_for_status()
            health = health_response.json()
    except (httpx.HTTPError, ValueError) as e:
        raise HTTPException(400, f"peer health check failed: {e}") from e
    name = body.name.strip() or str(health.get("hostname") or parsed.hostname or "")
    cred = PeerCredential(url=peer_url, secret=body.secret.strip(), name=name)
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
    try:
        target = normalize_peer_url(unquote(url).strip())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    creds = load_credentials()
    kept = [c for c in creds if c.url != target]
    if len(kept) == len(creds):
        raise HTTPException(404, "peer url not in list")
    save_credentials(kept)
    return {"ok": True, "removed": target, "count": len(kept)}


def run() -> None:
    import uvicorn

    port = int(os.environ.get("SLIPSTREAM_DAEMON_PORT", 8765))
    load_or_create_daemon_token()
    token_source = (
        "SLIPSTREAM_DAEMON_TOKEN"
        if os.environ.get("SLIPSTREAM_DAEMON_TOKEN", "").strip()
        else str(daemon_token_path())
    )
    print(f"Slipstream daemon authentication enabled (token source: {token_source})")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")
