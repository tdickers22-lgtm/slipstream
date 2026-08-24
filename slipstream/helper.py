"""Slipstream helper: proxies byte-range downloads and chunked uploads.

One helper runs on each VPS. Clients send (url, start, end) and the helper
streams back exact source bytes for downloads or relays exact client bytes to
an upload destination.
"""

import asyncio
import base64
import hashlib
import json
import logging
import os
import socket
import time
from contextlib import asynccontextmanager
from ipaddress import ip_address
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from . import __version__
from .constants import (
    HELPER_UPSTREAM_HINT_HEADER,
    HELPER_UPSTREAM_HINT_VALUE,
    helper_upstream_hint_enabled_from_env,
)
from .peers.discovery import serve_peer_advertisements
from .peers.mdns import register_peer_service
from .errors import DownloadError
from .probes.source import (
    SOURCE_CONTENT_RANGE_HEADER,
    SOURCE_CHANGED_HEADER,
    SOURCE_ETAG_HEADER,
    SOURCE_LAST_MODIFIED_HEADER,
    source_condition_headers,
    validate_content_range,
    validate_source_validators,
)

log = logging.getLogger("slipstream.helper")

SHARED_SECRET = os.environ.get("SLIPSTREAM_SECRET", "")
ALLOW_PRIVATE_TARGETS = os.environ.get("SLIPSTREAM_ALLOW_PRIVATE_TARGETS", "").lower() in {
    "1",
    "true",
    "yes",
}

# Connect and read timeouts. read=120s is the max gap between bytes on the
# upstream connection; without it, a dead upstream can hold a helper slot open
# forever. write/pool bounds are for ops hygiene, not correctness.
UPSTREAM_TIMEOUT = httpx.Timeout(connect=10.0, read=120.0, write=60.0, pool=10.0)


def _upstream_hint_headers() -> dict[str, str]:
    """Optional Range-GET hint for private origins / demos (see constants).

    Set ``SLIPSTREAM_HELPER_SEND_UPSTREAM_HINT=1`` to send the marker.
    """
    if helper_upstream_hint_enabled_from_env():
        return {HELPER_UPSTREAM_HINT_HEADER: HELPER_UPSTREAM_HINT_VALUE}
    return {}

METADATA_ADDRESSES = {
    "169.254.169.254",  # AWS, GCP, Azure, DigitalOcean, Hetzner, Oracle, ...
    "fd00:ec2::254",  # AWS IMDS IPv6
}
MAX_PROBE_BYTES = 4 * 1024 * 1024
MAX_UPLOAD_PROBE_BYTES = 4 * 1024 * 1024
STREAM_CHUNK_SIZE = 64 * 1024
CACHE_DIR = Path(os.environ.get("SLIPSTREAM_CACHE_DIR", "/tmp/slipstream-cache"))
CACHE_MAX_BYTES = int(os.environ.get("SLIPSTREAM_CACHE_MAX_BYTES", str(10 * 1024**3)))
CACHE_DEFAULT_TTL_SECONDS = int(os.environ.get("SLIPSTREAM_CACHE_TTL_SECONDS", str(24 * 60 * 60)))
CACHE_SIGNED_URLS = os.environ.get("SLIPSTREAM_CACHE_SIGNED_URLS", "").lower() in {
    "1",
    "true",
    "yes",
}
CACHE_VERIFY_HITS = os.environ.get("SLIPSTREAM_CACHE_VERIFY_HITS", "").lower() in {
    "1",
    "true",
    "yes",
}
CACHE_UNVALIDATED_PUBLIC = os.environ.get(
    "SLIPSTREAM_CACHE_UNVALIDATED_PUBLIC", ""
).lower() in {"1", "true", "yes"}
PEER_ADVERTISE = os.environ.get("SLIPSTREAM_PEER_ADVERTISE", "").lower() in {
    "1",
    "true",
    "yes",
}
PEER_DISCOVERY_PORT = int(os.environ.get("SLIPSTREAM_PEER_DISCOVERY_PORT", "8787"))
PEER_MDNS = os.environ.get("SLIPSTREAM_PEER_MDNS", "1").lower() not in {"0", "false", "no"}
_DISCOVERY_TRANSPORT: asyncio.DatagramTransport | None = None
_MDNS_PAIR: tuple[object, object] | None = None


async def _start_peer_advertisement() -> None:
    """Optionally advertise this helper to same-LAN daemon discovery."""
    global _DISCOVERY_TRANSPORT, _MDNS_PAIR
    if not PEER_ADVERTISE:
        return
    url = _advertised_helper_url()
    try:
        _DISCOVERY_TRANSPORT = await serve_peer_advertisements(
            url,
            name=socket.gethostname(),
            requires_auth=bool(SHARED_SECRET),
            port=PEER_DISCOVERY_PORT,
        )
        log.info("advertising Slipstream peer helper at %s", url)
    except OSError as e:
        log.warning("could not start Slipstream peer advertisement: %s", e)

    if PEER_MDNS:
        port = int(os.environ.get("PORT", 8001))
        reg = register_peer_service(
            url,
            name=socket.gethostname(),
            port=port,
            requires_auth=bool(SHARED_SECRET),
        )
        if reg is not None:
            _MDNS_PAIR = reg
            log.info("registered mDNS service _slipstream._tcp for LAN discovery")


async def _stop_peer_advertisement() -> None:
    global _DISCOVERY_TRANSPORT, _MDNS_PAIR
    if _DISCOVERY_TRANSPORT is not None:
        _DISCOVERY_TRANSPORT.close()
        _DISCOVERY_TRANSPORT = None
    if _MDNS_PAIR is not None:
        zc, info = _MDNS_PAIR
        try:
            zc.unregister_service(info)
        except Exception:  # noqa: BLE001
            pass
        try:
            zc.close()
        except Exception:  # noqa: BLE001
            pass
        _MDNS_PAIR = None


@asynccontextmanager
async def _lifespan(_: FastAPI):
    await _start_peer_advertisement()
    try:
        yield
    finally:
        await _stop_peer_advertisement()


app = FastAPI(
    title="Slipstream Helper",
    version=__version__,
    lifespan=_lifespan,
    docs_url=None,
    redoc_url=None,
)


def _advertised_helper_url() -> str:
    explicit = os.environ.get("SLIPSTREAM_HELPER_PUBLIC_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    host = os.environ.get("SLIPSTREAM_HELPER_HOST", "").strip()
    if not host:
        try:
            host = socket.gethostbyname(socket.gethostname())
        except OSError:
            host = "127.0.0.1"
    port = int(os.environ.get("PORT", 8001))
    return f"http://{host}:{port}"


def _cache_enabled() -> bool:
    return CACHE_MAX_BYTES > 0


def _cache_lookup_key(url: str, start: int, end: int) -> str:
    return hashlib.sha256(f"{url}\n{start}\n{end}".encode("utf-8")).hexdigest()


def _content_identity(url: str, start: int, end: int, headers: httpx.Headers, sha256: str) -> str:
    parts = [
        url,
        str(start),
        str(end),
        headers.get("etag") or "",
        headers.get("last-modified") or "",
        headers.get("content-range") or "",
        sha256,
    ]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _source_proof_headers(
    content_range: str,
    etag: str | None,
    last_modified: str | None,
) -> dict[str, str]:
    """Describe the origin response that a helper verified before streaming."""
    headers = {SOURCE_CONTENT_RANGE_HEADER: content_range}
    if etag:
        headers[SOURCE_ETAG_HEADER] = etag
    if last_modified:
        headers[SOURCE_LAST_MODIFIED_HEADER] = last_modified
    return headers


def _cache_paths(url: str, start: int, end: int) -> tuple[Path, Path]:
    key = _cache_lookup_key(url, start, end)
    shard = CACHE_DIR / key[:2]
    return shard / f"{key}.bin", shard / f"{key}.json"


def _parse_cache_control(value: str | None) -> dict[str, str | bool]:
    directives: dict[str, str | bool] = {}
    if not value:
        return directives
    for part in value.split(","):
        token = part.strip()
        if not token:
            continue
        if "=" in token:
            key, raw = token.split("=", 1)
            directives[key.lower()] = raw.strip().strip('"')
        else:
            directives[token.lower()] = True
    return directives


def _cache_expiry(headers: httpx.Headers) -> float:
    cc = _parse_cache_control(headers.get("cache-control"))
    if "immutable" in cc:
        return time.time() + 365 * 24 * 60 * 60
    max_age = cc.get("s-maxage", cc.get("max-age"))
    if isinstance(max_age, str):
        try:
            return time.time() + max(0, int(max_age))
        except ValueError:
            pass
    return time.time() + CACHE_DEFAULT_TTL_SECONDS


def _is_cacheable(url: str, headers: httpx.Headers) -> bool:
    if not _cache_enabled():
        return False
    parsed = urlparse(url)
    if parsed.query and not CACHE_SIGNED_URLS:
        return False
    cc = _parse_cache_control(headers.get("cache-control"))
    if "no-store" in cc or "private" in cc:
        return False
    if "set-cookie" in headers:
        return False
    has_validator = bool(headers.get("etag") or headers.get("last-modified"))
    if has_validator or "immutable" in cc:
        return True
    explicitly_public = "public" in cc
    return CACHE_UNVALIDATED_PUBLIC and explicitly_public


def _metadata_is_fresh(meta: dict) -> bool:
    return float(meta.get("expires_at") or 0) > time.time()


def _file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _cached_entry(
    url: str,
    start: int,
    end: int,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
) -> tuple[Path, dict] | None:
    data_path, meta_path = _cache_paths(url, start, end)
    if not data_path.exists() or not meta_path.exists():
        return None
    try:
        meta = json.loads(meta_path.read_text())
    except (json.JSONDecodeError, OSError):
        data_path.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
        return None
    try:
        data_size = data_path.stat().st_size
    except OSError:
        return None
    expected = end - start + 1
    if (
        meta.get("url") != url
        or int(meta.get("start", -1)) != start
        or int(meta.get("end", -1)) != end
        or int(meta.get("size", -1)) != expected
        or not _metadata_is_fresh(meta)
        or data_size != expected
    ):
        return None
    try:
        validate_content_range(
            {"Content-Range": str(meta.get("content_range") or "")},
            start,
            end,
        )
    except DownloadError:
        data_path.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
        return None
    if etag and meta.get("etag") != etag:
        return None
    if last_modified and meta.get("last_modified") != last_modified:
        return None
    if CACHE_VERIFY_HITS and meta.get("sha256") != _file_sha256(data_path):
        data_path.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
        return None
    return data_path, meta


async def _iter_file(path: Path):
    with open(path, "rb") as f:
        while True:
            data = f.read(STREAM_CHUNK_SIZE)
            if not data:
                break
            yield data
            await asyncio.sleep(0)


def _parse_forward_headers(raw_headers: list[str] | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    for raw in raw_headers or []:
        if ":" not in raw:
            raise HTTPException(400, f"invalid forwarded header {raw!r}; expected 'Name: value'")
        name, value = raw.split(":", 1)
        name = name.strip()
        if not name:
            raise HTTPException(400, "forwarded header name cannot be empty")
        lower = name.lower()
        if lower in {
            "host",
            "content-length",
            "content-range",
            "transfer-encoding",
            "connection",
            "proxy-authorization",
        }:
            raise HTTPException(400, f"refusing to forward reserved header {name!r}")
        headers[name] = value.strip()
    return headers


def _decode_forward_header_blob(value: str | None) -> list[str]:
    if not value:
        return []
    try:
        payload = base64.urlsafe_b64decode(value.encode("ascii"))
        decoded = json.loads(payload.decode("utf-8"))
    except (ValueError, json.JSONDecodeError) as e:
        raise HTTPException(400, "invalid target header blob") from e
    if not isinstance(decoded, list) or not all(isinstance(item, str) for item in decoded):
        raise HTTPException(400, "target header blob must encode a JSON string list")
    return decoded


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    tmp.replace(path)


def _enforce_cache_limit() -> None:
    if not _cache_enabled() or not CACHE_DIR.exists():
        return
    entries: list[tuple[float, int, Path, Path]] = []
    total = 0
    for meta_path in CACHE_DIR.glob("*/*.json"):
        data_path = meta_path.with_suffix(".bin")
        if not data_path.exists():
            meta_path.unlink(missing_ok=True)
            continue
        try:
            meta = json.loads(meta_path.read_text())
            created = float(meta.get("created_at_epoch") or data_path.stat().st_mtime)
            size = data_path.stat().st_size
        except (json.JSONDecodeError, OSError):
            data_path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            continue
        total += size
        entries.append((created, size, data_path, meta_path))
    if total <= CACHE_MAX_BYTES:
        return
    for _, size, data_path, meta_path in sorted(entries):
        data_path.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
        total -= size
        if total <= CACHE_MAX_BYTES:
            break


async def _resolve_addresses(host: str) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


async def _validate_url(url: str) -> None:
    """Reject schemes, hosts, and addresses that could lead to SSRF.

    This is a best-effort check at request time. A malicious upstream can still
    redirect us to a private address via 3xx, so we also set follow_redirects=False
    and manually validate each hop below.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(400, f"unsupported scheme: {parsed.scheme!r}")
    if not parsed.hostname:
        raise HTTPException(400, "URL has no host")

    try:
        addresses = await _resolve_addresses(parsed.hostname)
    except socket.gaierror as e:
        raise HTTPException(400, f"DNS resolution failed: {e}") from e

    for addr in addresses:
        if addr in METADATA_ADDRESSES:
            raise HTTPException(400, "refusing to fetch cloud metadata endpoint")
        try:
            ip = ip_address(addr)
        except ValueError:
            continue
        if ALLOW_PRIVATE_TARGETS:
            continue
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise HTTPException(400, f"refusing to fetch internal address {addr}")


async def _follow_redirects(
    client: httpx.AsyncClient, url: str, headers: dict, max_hops: int = 5
) -> httpx.Response:
    """Manually follow redirects, re-validating each hop against SSRF rules."""
    for _ in range(max_hops):
        req = client.build_request("GET", url, headers=headers)
        r = await client.send(req, stream=True)
        if r.status_code not in (301, 302, 303, 307, 308):
            return r
        location = r.headers.get("location")
        await r.aclose()
        if not location:
            raise HTTPException(502, f"redirect {r.status_code} without Location header")
        # Resolve relative redirects against the current URL.
        url = str(httpx.URL(url).join(location))
        await _validate_url(url)
    raise HTTPException(502, "too many redirects")


def _relay_aes_key_from_client_pub(client_pub_b64: str) -> bytes:
    """Derive AES-256 key for encrypting a /fetch body (helper side)."""
    from .crypto.relay import (
        RelayCryptoError,
        crypto_available,
        hkdf_aes_key,
        load_helper_x25519_private,
        x25519_derive_shared,
    )

    if not crypto_available():
        raise HTTPException(
            503,
            "relay encryption requires the cryptography package on the helper",
        )
    priv = load_helper_x25519_private()
    if not priv:
        raise HTTPException(
            503,
            "relay encryption requested but SLIPSTREAM_RELAY_X25519_PRIVATE_KEY is not set",
        )
    try:
        peer_pub = base64.b64decode(client_pub_b64, validate=True)
    except Exception as e:
        raise HTTPException(400, "invalid X-Slipstream-Client-Pub") from e
    if len(peer_pub) != 32:
        raise HTTPException(400, "X-Slipstream-Client-Pub must decode to 32 bytes")
    try:
        shared = x25519_derive_shared(priv, peer_pub)
        return hkdf_aes_key(shared)
    except RelayCryptoError as e:
        raise HTTPException(400, str(e)) from e


@app.get("/health")
async def health():
    from .crypto.relay import health_relay_crypto_payload

    return {
        "status": "ok",
        "region": os.environ.get("FLY_REGION", ""),
        "hostname": socket.gethostname(),
        "cache": {
            "enabled": _cache_enabled(),
            "dir": str(CACHE_DIR) if _cache_enabled() else "",
            "max_bytes": CACHE_MAX_BYTES,
        },
        "upload": {"content_range_relay": True, "target_probe": True},
        "allow_private_targets": ALLOW_PRIVATE_TARGETS,
        "relay_crypto": health_relay_crypto_payload(),
    }


def _require_auth(authorization: Optional[str]) -> None:
    if SHARED_SECRET and authorization != f"Bearer {SHARED_SECRET}":
        raise HTTPException(401, "unauthorized")


@app.get("/probe")
async def probe(
    url: str = Query(..., description="absolute source URL"),
    bytes: int = Query(262144, ge=1, le=MAX_PROBE_BYTES),
    authorization: Optional[str] = Header(None),
):
    _require_auth(authorization)
    await _validate_url(url)

    req_headers = {
        "Range": f"bytes=0-{bytes - 1}",
        "Accept-Encoding": "identity",
        **_upstream_hint_headers(),
    }

    client = httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT, follow_redirects=False)
    t0 = time.perf_counter()
    try:
        upstream = await _follow_redirects(client, url, req_headers)
        first_byte_ms = (time.perf_counter() - t0) * 1000
    except httpx.HTTPError as e:
        await client.aclose()
        log.warning("probe upstream error for %s: %s", url, e)
        raise HTTPException(502, f"upstream error: {e}") from e
    except HTTPException:
        await client.aclose()
        raise

    if upstream.status_code != 206:
        status = upstream.status_code
        await upstream.aclose()
        await client.aclose()
        log.warning("probe source did not honor Range for %s: status %d", url, status)
        raise HTTPException(
            502,
            f"source did not honor Range (status {status}); slipstream requires a range-supporting source",
        )

    try:
        validate_content_range(upstream.headers, 0, bytes - 1)
    except DownloadError as e:
        await upstream.aclose()
        await client.aclose()
        raise HTTPException(502, f"invalid source range response: {e}") from e

    received = 0
    try:
        async for chunk in upstream.aiter_raw(chunk_size=65536):
            received += len(chunk)
    finally:
        await upstream.aclose()
        await client.aclose()

    elapsed = time.perf_counter() - t0
    if received != bytes:
        raise HTTPException(502, f"probe short read: got {received} of {bytes} bytes")

    return {
        "status": "ok",
        "region": os.environ.get("FLY_REGION", ""),
        "hostname": socket.gethostname(),
        "bytes": received,
        "elapsed_ms": round(elapsed * 1000, 3),
        "first_byte_ms": round(first_byte_ms, 3),
        "throughput_mbps": round(received * 8 / elapsed / 1e6, 3) if elapsed > 0 else 0,
    }


@app.get("/cache")
async def cache_status(
    url: str = Query(..., description="absolute source URL"),
    start: int = Query(..., ge=0),
    end: int = Query(..., ge=0),
    etag: str | None = Query(None),
    last_modified: str | None = Query(None),
    authorization: Optional[str] = Header(None),
):
    _require_auth(authorization)
    if end < start:
        raise HTTPException(400, "end must be >= start")
    await _validate_url(url)
    entry = _cached_entry(url, start, end, etag=etag, last_modified=last_modified)
    if not entry:
        return {"hit": False}
    _, meta = entry
    return {
        "hit": True,
        "bytes": meta["size"],
        "sha256": meta.get("sha256", ""),
        "content_identity": meta.get("content_identity", ""),
        "expires_at": meta.get("expires_at", 0),
    }


@app.get("/self-probe")
async def self_probe(
    bytes: int = Query(262144, ge=1, le=MAX_PROBE_BYTES),
    authorization: Optional[str] = Header(None),
):
    """Serve ``bytes`` zero bytes so a client can measure the LAN leg.

    LAN peers use this to let a target device measure ``peer -> target``
    throughput in isolation from any source-side bottleneck.
    """
    _require_auth(authorization)

    async def zeros():
        remaining = bytes
        while remaining > 0:
            chunk = b"\0" * min(STREAM_CHUNK_SIZE, remaining)
            remaining -= len(chunk)
            yield chunk
            await asyncio.sleep(0)

    return StreamingResponse(
        zeros(),
        media_type="application/octet-stream",
        headers={"Content-Length": str(bytes)},
    )


@app.post("/upload-probe")
async def upload_probe(
    request: Request,
    bytes: int = Query(262144, ge=1, le=MAX_UPLOAD_PROBE_BYTES),
    authorization: Optional[str] = Header(None),
):
    _require_auth(authorization)
    received = 0
    t0 = time.perf_counter()
    async for chunk in request.stream():
        received += len(chunk)
        if received > bytes:
            raise HTTPException(400, f"probe body exceeded {bytes} bytes")
    elapsed = time.perf_counter() - t0
    if received != bytes:
        raise HTTPException(400, f"probe short read: got {received} of {bytes} bytes")
    return {
        "status": "ok",
        "region": os.environ.get("FLY_REGION", ""),
        "hostname": socket.gethostname(),
        "bytes": received,
        "elapsed_ms": round(elapsed * 1000, 3),
        "throughput_mbps": round(received * 8 / elapsed / 1e6, 3) if elapsed > 0 else 0,
    }


@app.post("/upload-target-probe")
async def upload_target_probe(
    url: str = Query(..., description="absolute upload destination URL"),
    bytes: int = Query(262144, ge=1, le=MAX_UPLOAD_PROBE_BYTES),
    authorization: Optional[str] = Header(None),
):
    """Measure helper-to-receiver upload throughput without mutating target files."""
    _require_auth(authorization)
    await _validate_url(url)
    probe_url = str(httpx.URL(url).copy_with(path="/_slipstream/upload-probe", query=None, fragment=None))
    body = b"\0" * bytes
    client = httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT, follow_redirects=False)
    t0 = time.perf_counter()
    try:
        r = await client.post(
            probe_url,
            params={"bytes": bytes},
            headers={"Content-Type": "application/octet-stream"},
            content=body,
        )
        r.raise_for_status()
        data = r.json()
    except httpx.HTTPError as e:
        raise HTTPException(502, f"target upload probe failed: {e}") from e
    except ValueError as e:
        raise HTTPException(502, "target upload probe returned invalid JSON") from e
    finally:
        elapsed = time.perf_counter() - t0
        await client.aclose()
    received = int(data.get("bytes") or 0)
    if received != bytes:
        raise HTTPException(502, f"target upload probe short read: got {received} of {bytes}")
    target_mbps = float(data.get("throughput_mbps") or 0.0)
    if target_mbps <= 0:
        target_mbps = bytes * 8 / elapsed / 1e6 if elapsed > 0 else 0.0
    return {
        "status": "ok",
        "region": os.environ.get("FLY_REGION", ""),
        "hostname": socket.gethostname(),
        "bytes": received,
        "elapsed_ms": round(elapsed * 1000, 3),
        "throughput_mbps": round(target_mbps, 3),
    }


@app.put("/upload")
async def upload(
    request: Request,
    url: str = Query(..., description="absolute upload destination URL"),
    start: int = Query(..., ge=0),
    end: int = Query(..., ge=0),
    size: int = Query(..., ge=1),
    sha256: str | None = Query(None),
    upload_id: str = Query(..., min_length=1, max_length=256),
    file_sha256: str = Query(..., pattern=r"^[0-9a-f]{64}$"),
    content_type: str = Query("application/octet-stream"),
    target_header: list[str] | None = Query(None),
    x_slipstream_target_headers: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    _require_auth(authorization)
    if end < start:
        raise HTTPException(400, "end must be >= start")
    if end >= size:
        raise HTTPException(400, "end must be < size")

    await _validate_url(url)
    expected = end - start + 1
    forwarded_header_values = [*(target_header or []), *_decode_forward_header_blob(x_slipstream_target_headers)]
    forwarded_headers = _parse_forward_headers(forwarded_header_values)
    headers = {
        **forwarded_headers,
        "Content-Type": content_type,
        "Content-Range": f"bytes {start}-{end}/{size}",
        "Content-Length": str(expected),
        "X-Slipstream-Chunk-SHA256": sha256 or "",
        "X-Slipstream-Upload-ID": upload_id,
        "X-Slipstream-File-SHA256": file_sha256,
    }

    received = 0
    hasher = hashlib.sha256()

    async def body_stream():
        nonlocal received
        async for chunk in request.stream():
            if not chunk:
                continue
            received += len(chunk)
            if received > expected:
                raise HTTPException(400, f"upload body exceeded {expected} bytes")
            hasher.update(chunk)
            yield chunk

    client = httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT, follow_redirects=False)
    t0 = time.perf_counter()
    try:
        upstream = await client.put(url, headers=headers, content=body_stream())
    except httpx.HTTPError as e:
        await client.aclose()
        log.warning("upload upstream error for %s [%d-%d]: %s", url, start, end, e)
        raise HTTPException(502, f"upstream upload error: {e}") from e
    except HTTPException:
        await client.aclose()
        raise
    finally:
        elapsed = time.perf_counter() - t0

    try:
        if received != expected:
            raise HTTPException(400, f"upload short read: got {received} of {expected} bytes")
        digest = hasher.hexdigest()
        if sha256 and digest != sha256:
            raise HTTPException(400, "upload body SHA-256 did not match declared digest")
        if upstream.status_code < 200 or upstream.status_code >= 300:
            body = (await upstream.aread())[:512].decode("utf-8", "replace")
            raise HTTPException(
                502,
                f"upload destination returned HTTP {upstream.status_code}: {body}",
            )
        return {
            "status": "ok",
            "upstream_status": upstream.status_code,
            "bytes": received,
            "sha256": digest,
            "elapsed_ms": round(elapsed * 1000, 3),
            "throughput_mbps": round(received * 8 / elapsed / 1e6, 3) if elapsed > 0 else 0,
        }
    finally:
        await upstream.aclose()
        await client.aclose()


@app.get("/fetch")
async def fetch(
    url: str = Query(..., description="absolute source URL"),
    start: int = Query(..., ge=0),
    end: int = Query(..., ge=0),
    size: int | None = Query(None, ge=1),
    etag: str | None = Query(None),
    last_modified: str | None = Query(None),
    authorization: Optional[str] = Header(None),
    x_slipstream_client_pub: Optional[str] = Header(None),
):
    _require_auth(authorization)

    if end < start:
        raise HTTPException(400, "end must be >= start")
    if size is not None and end >= size:
        raise HTTPException(400, "end must be < size")

    await _validate_url(url)
    expected = end - start + 1

    aes_key: bytes | None = None
    if x_slipstream_client_pub:
        aes_key = _relay_aes_key_from_client_pub(x_slipstream_client_pub.strip())
    relay_aad_context = b""
    relay_crypto_version = ""
    if aes_key:
        from .crypto.relay import RELAY_CRYPTO_VERSION, relay_request_aad

        relay_crypto_version = RELAY_CRYPTO_VERSION
        relay_aad_context = relay_request_aad(
            url,
            start,
            end,
            etag,
            last_modified,
        )

    cached = _cached_entry(url, start, end, etag=etag, last_modified=last_modified)
    if cached:
        data_path, meta = cached
        try:
            validate_content_range(
                {"Content-Range": str(meta.get("content_range") or "")},
                start,
                end,
                size,
            )
        except DownloadError:
            # Old or malformed cache metadata cannot prove byte placement.
            cached = None

    if cached:
        data_path, meta = cached
        proof_headers = _source_proof_headers(
            str(meta["content_range"]),
            meta.get("etag"),
            meta.get("last_modified"),
        )
        if aes_key:
            from .crypto.relay import encrypt_upstream_chunks

            async def enc_cached():
                async for rec in encrypt_upstream_chunks(
                    _iter_file(data_path),
                    aes_key,
                    aad_context=relay_aad_context,
                ):
                    yield rec

            return StreamingResponse(
                enc_cached(),
                media_type="application/octet-stream",
                headers={
                    **proof_headers,
                    "X-Slipstream-Enc": relay_crypto_version,
                    "X-Slipstream-Plain-Bytes": str(expected),
                    "X-Slipstream-Cache": "HIT",
                },
            )
        return StreamingResponse(
            _iter_file(data_path),
            media_type="application/octet-stream",
            headers={
                **proof_headers,
                "Content-Length": str(expected),
                "X-Slipstream-Cache": "HIT",
            },
        )

    # identity encoding is critical: without it, the source may gzip the
    # response and byte ranges become ambiguous between compressed and
    # decompressed bytes.
    req_headers = {
        "Range": f"bytes={start}-{end}",
        "Accept-Encoding": "identity",
        **source_condition_headers(etag, last_modified, range_request=True),
        **_upstream_hint_headers(),
    }

    client = httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT, follow_redirects=False)
    try:
        upstream = await _follow_redirects(client, url, req_headers)
    except httpx.HTTPError as e:
        await client.aclose()
        log.warning("upstream error for %s [%d-%d]: %s", url, start, end, e)
        raise HTTPException(502, f"upstream error: {e}") from e
    except HTTPException:
        await client.aclose()
        raise

    # Demand 206 Partial Content. A 200 would mean the source ignored Range
    # and is sending the whole file, which would corrupt adjacent chunks when
    # written at `start`. Fail closed.
    if upstream.status_code != 206:
        status = upstream.status_code
        await upstream.aclose()
        await client.aclose()
        log.warning("upstream did not honor Range for %s: status %d", url, status)
        if req_headers.get("If-Range") and status in {200, 412}:
            raise HTTPException(
                409,
                "source representation changed while fulfilling the range request",
                headers={SOURCE_CHANGED_HEADER: "1"},
            )
        raise HTTPException(
            502,
            f"source did not honor Range (status {status}); slipstream requires a range-supporting source",
        )

    try:
        validate_content_range(upstream.headers, start, end, size)
        validate_source_validators(upstream.headers, etag, last_modified)
    except DownloadError as e:
        await upstream.aclose()
        await client.aclose()
        raise HTTPException(
            409,
            f"source representation changed: {e}",
            headers={SOURCE_CHANGED_HEADER: "1"},
        ) from e

    proof_headers = _source_proof_headers(
        upstream.headers["content-range"],
        upstream.headers.get("etag"),
        upstream.headers.get("last-modified"),
    )

    cacheable = _is_cacheable(url, upstream.headers)
    cache_file = None
    cache_tmp: Path | None = None
    cache_data: Path | None = None
    cache_meta: Path | None = None
    if cacheable:
        cache_data, cache_meta = _cache_paths(url, start, end)
        cache_tmp = cache_data.with_name(f"{cache_data.name}.{os.getpid()}.{time.time_ns()}.tmp")
        try:
            cache_data.parent.mkdir(parents=True, exist_ok=True)
            cache_file = open(cache_tmp, "wb")
        except OSError as e:
            log.warning("cache disabled for this chunk; could not open %s: %s", cache_tmp, e)
            cache_file = None
            cache_tmp = None

    async def plaintext_stream():
        # aiter_raw (not aiter_bytes) yields undecoded wire bytes. We never want
        # httpx to decompress: if the source ignores identity and gzips anyway,
        # partial ranges aren't valid gzip streams and decoding would fail.
        nonlocal cache_file, cache_tmp
        received = 0
        hasher = hashlib.sha256()
        try:
            async for chunk in upstream.aiter_raw(chunk_size=STREAM_CHUNK_SIZE):
                received += len(chunk)
                hasher.update(chunk)
                if cache_file is not None:
                    try:
                        cache_file.write(chunk)
                    except OSError as e:
                        log.warning("cache write failed for %s [%d-%d]: %s", url, start, end, e)
                        cache_file.close()
                        if cache_tmp is not None:
                            cache_tmp.unlink(missing_ok=True)
                        cache_file = None
                        cache_tmp = None
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()
            if cache_file is not None:
                cache_file.close()
                if received == expected and cache_tmp is not None and cache_data is not None and cache_meta is not None:
                    sha256 = hasher.hexdigest()
                    try:
                        cache_tmp.replace(cache_data)
                        _atomic_write_json(
                            cache_meta,
                            {
                                "url": url,
                                "start": start,
                                "end": end,
                                "size": expected,
                                "sha256": sha256,
                                "content_identity": _content_identity(
                                    url, start, end, upstream.headers, sha256
                                ),
                                "etag": upstream.headers.get("etag"),
                                "last_modified": upstream.headers.get("last-modified"),
                                "cache_control": upstream.headers.get("cache-control"),
                                "created_at_epoch": time.time(),
                                "expires_at": _cache_expiry(upstream.headers),
                            },
                        )
                        _enforce_cache_limit()
                    except OSError as e:
                        log.warning("cache commit failed for %s [%d-%d]: %s", url, start, end, e)
                        cache_data.unlink(missing_ok=True)
                        cache_meta.unlink(missing_ok=True)
                elif cache_tmp is not None:
                    cache_tmp.unlink(missing_ok=True)

    if aes_key:
        from .crypto.relay import encrypt_upstream_chunks

        async def enc_body():
            async for rec in encrypt_upstream_chunks(
                plaintext_stream(),
                aes_key,
                aad_context=relay_aad_context,
            ):
                yield rec

        return StreamingResponse(
            enc_body(),
            media_type="application/octet-stream",
            headers={
                **proof_headers,
                "X-Slipstream-Enc": relay_crypto_version,
                "X-Slipstream-Plain-Bytes": str(expected),
                "X-Slipstream-Cache": "MISS" if cacheable else "BYPASS",
            },
        )

    return StreamingResponse(
        plaintext_stream(),
        media_type="application/octet-stream",
        headers={
            **proof_headers,
            "Content-Length": str(expected),
            "X-Slipstream-Cache": "MISS" if cacheable else "BYPASS",
        },
    )


def run():
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    port = int(os.environ.get("PORT", 8001))
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")
