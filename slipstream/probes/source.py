"""Resolve a source URL: follow redirects and collect size/range metadata."""

from __future__ import annotations

import sys
import re
from collections.abc import Mapping
from ipaddress import ip_address
from os import environ

import httpx

from ..errors import DownloadError
from ..models import SourceInfo

_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_LOOPBACK_HOSTS = {"localhost", "0.0.0.0"}
_METADATA_ADDRESSES = {"169.254.169.254", "fd00:ec2::254"}
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+)$", re.IGNORECASE)

SOURCE_CONTENT_RANGE_HEADER = "X-Slipstream-Source-Content-Range"
SOURCE_CHANGED_HEADER = "X-Slipstream-Source-Changed"
SOURCE_ETAG_HEADER = "X-Slipstream-Source-ETag"
SOURCE_LAST_MODIFIED_HEADER = "X-Slipstream-Source-Last-Modified"


def parse_content_range(value: str | None) -> tuple[int, int, int]:
    """Parse a satisfiable byte ``Content-Range`` or fail closed.

    Ranged downloads need a concrete complete length. Wildcard forms are
    useful for 416 responses, but cannot prove that a 206 body belongs at the
    requested offset in the representation resolved before the transfer.
    """
    match = _CONTENT_RANGE_RE.fullmatch((value or "").strip())
    if not match:
        raise DownloadError(f"invalid or missing Content-Range: {value!r}")
    start, end, total = (int(part) for part in match.groups())
    if start > end or end >= total:
        raise DownloadError(f"invalid Content-Range bounds: {value!r}")
    return start, end, total


def validate_content_range(
    headers: Mapping[str, str],
    expected_start: int,
    expected_end: int,
    expected_total: int | None = None,
    *,
    header_name: str = "Content-Range",
) -> tuple[int, int, int]:
    """Require a 206 range to describe exactly the bytes that were requested."""
    start, end, total = parse_content_range(headers.get(header_name))
    if (start, end) != (expected_start, expected_end):
        raise DownloadError(
            f"Content-Range mismatch: requested bytes {expected_start}-{expected_end}, "
            f"got {start}-{end}/{total}"
        )
    if expected_total is not None and total != expected_total:
        raise DownloadError(
            f"source size changed: expected {expected_total} bytes, got {total}"
        )
    return start, end, total


def strong_etag(etag: str | None) -> str | None:
    """Return a syntactically usable strong ETag, otherwise ``None``."""
    value = (etag or "").strip()
    if len(value) < 2 or value[:2].lower() == "w/":
        return None
    if not (value.startswith('"') and value.endswith('"')):
        return None
    return value


def source_condition_headers(
    etag: str | None,
    last_modified: str | None,
    *,
    range_request: bool,
) -> dict[str, str]:
    """Build a fail-safe conditional request from resolved source metadata."""
    strong = strong_etag(etag)
    if range_request:
        validator = strong or (last_modified or "").strip()
        return {"If-Range": validator} if validator else {}
    if strong:
        return {"If-Match": strong}
    if last_modified:
        return {"If-Unmodified-Since": last_modified}
    return {}


def validate_source_validators(
    headers: Mapping[str, str],
    expected_etag: str | None,
    expected_last_modified: str | None,
    *,
    etag_header: str = "ETag",
    last_modified_header: str = "Last-Modified",
) -> None:
    """Reject response validators that disagree with the resolved source.

    A validator may be absent from a conditional response; in that case the
    successful conditional status is the server's assertion that it matched.
    If a response does include the validator, however, it must agree exactly.
    """
    actual_etag = headers.get(etag_header)
    if expected_etag and actual_etag and actual_etag != expected_etag:
        raise DownloadError(
            f"source ETag changed: expected {expected_etag!r}, got {actual_etag!r}"
        )
    actual_last_modified = headers.get(last_modified_header)
    if (
        expected_last_modified
        and actual_last_modified
        and actual_last_modified != expected_last_modified
    ):
        raise DownloadError(
            "source Last-Modified changed: "
            f"expected {expected_last_modified!r}, got {actual_last_modified!r}"
        )


async def resolve_source(client: httpx.AsyncClient, url: str) -> SourceInfo:
    """Return size and range capability for ``url``.

    Issues a HEAD first. If the server omits size or ``Accept-Ranges``, falls
    back to a streamed 1-byte Range GET so a server that ignores Range cannot
    accidentally dump an entire body into memory.
    """
    try:
        head = await _request_following_redirects(
            client, "HEAD", url, headers={"Accept-Encoding": "identity"}
        )
        head.raise_for_status()
    except httpx.HTTPError as e:
        try:
            final_url, size, supports_ranges, etag, last_modified = (
                await _range_source_probe(client, url, 0, False)
            )
        except DownloadError as probe_error:
            raise DownloadError(
                f"HEAD failed for {url}: {e}; fallback range probe failed: "
                f"{probe_error}"
            ) from e
        if size <= 0:
            raise DownloadError("source did not return a usable size")
        return SourceInfo(
            final_url=final_url,
            size=size,
            supports_ranges=supports_ranges,
            etag=etag,
            last_modified=last_modified,
        )

    final_url = str(head.url)
    content_length = head.headers.get("content-length")
    try:
        size = int(content_length or 0)
    except ValueError as e:
        raise DownloadError("source returned an invalid Content-Length") from e
    if size < 0:
        raise DownloadError("source returned a negative Content-Length")
    supports_ranges = head.headers.get("accept-ranges", "").lower() == "bytes"
    etag = head.headers.get("etag")
    last_modified = head.headers.get("last-modified")
    cache_control = head.headers.get("cache-control")

    # An explicit zero-length HEAD is a valid object. Treat it as a direct
    # whole response so the transfer still performs a conditional GET rather
    # than finalizing solely from metadata.
    if content_length is not None and size == 0:
        return SourceInfo(
            final_url=final_url,
            size=0,
            supports_ranges=False,
            etag=etag,
            last_modified=last_modified,
            cache_control=cache_control,
        )

    if size <= 0 or not supports_ranges:
        final_url, size, supports_ranges, probe_etag, probe_last_modified = await _range_source_probe(
            client, final_url, size, supports_ranges
        )
        _require_matching_probe_validator("ETag", etag, probe_etag)
        _require_matching_probe_validator(
            "Last-Modified", last_modified, probe_last_modified
        )
        etag = probe_etag or etag
        last_modified = probe_last_modified or last_modified

    if size <= 0:
        raise DownloadError("source did not return a usable size")

    if not supports_ranges:
        print(
            "warning: source does not appear to support byte ranges; "
            "using direct download only",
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


async def _range_source_probe(
    client: httpx.AsyncClient, url: str, known_size: int, known_ranges: bool
) -> tuple[str, int, bool, str | None, str | None]:
    """Use a 1-byte Range GET to confirm range support and/or discover size."""
    try:
        probe = await _stream_following_redirects(
            client,
            "GET",
            url,
            headers={"Range": "bytes=0-0", "Accept-Encoding": "identity"},
        )
        try:
            final_url = str(probe.url)
            etag = probe.headers.get("etag")
            last_modified = probe.headers.get("last-modified")
            if probe.status_code == 206:
                _, _, size = validate_content_range(
                    probe.headers,
                    0,
                    0,
                    known_size if known_size > 0 else None,
                )
                received = len(probe.content) if probe.is_stream_consumed else 0
                if not probe.is_stream_consumed:
                    async for chunk in probe.aiter_raw():
                        received += len(chunk)
                        if received > 1:
                            raise DownloadError(
                                "range-probe GET returned more than one byte"
                            )
                if received != 1:
                    raise DownloadError(
                        f"range-probe GET returned {received} bytes; expected 1"
                    )
                return final_url, size, True, etag, last_modified
            if probe.status_code == 200 and known_size <= 0:
                try:
                    size = int(probe.headers.get("content-length") or 0)
                except ValueError as e:
                    raise DownloadError(
                        "range-probe GET returned an invalid Content-Length"
                    ) from e
                return final_url, size, known_ranges, etag, last_modified
            if probe.status_code == 200:
                content_length = probe.headers.get("content-length")
                if content_length is not None:
                    try:
                        response_size = int(content_length)
                    except ValueError as e:
                        raise DownloadError(
                            "range-probe GET returned an invalid Content-Length"
                        ) from e
                    if response_size != known_size:
                        raise DownloadError(
                            f"source size changed: expected {known_size} bytes, "
                            f"got {response_size}"
                        )
            return final_url, known_size, known_ranges, etag, last_modified
        finally:
            await probe.aclose()
    except httpx.HTTPError as e:
        raise DownloadError(f"range-probe GET failed: {e}") from e


def _require_matching_probe_validator(
    name: str, head_value: str | None, probe_value: str | None
) -> None:
    if head_value and probe_value and head_value != probe_value:
        raise DownloadError(
            f"source {name} changed while resolving: "
            f"HEAD returned {head_value!r}, range GET returned {probe_value!r}"
        )


async def _request_following_redirects(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    headers: dict[str, str],
    max_hops: int = 5,
) -> httpx.Response:
    """Follow redirects explicitly so each hop can be validated."""
    current = url
    for hop in range(max_hops):
        _validate_source_url(current, enforce_private=hop > 0)
        response = await client.request(
            method,
            current,
            headers=headers,
            follow_redirects=False,
        )
        if response.status_code not in _REDIRECT_STATUSES:
            return response
        location = response.headers.get("location")
        await response.aclose()
        if not location:
            raise DownloadError(f"redirect {response.status_code} without Location header")
        current = str(httpx.URL(current).join(location))
    raise DownloadError("too many source redirects")


async def _stream_following_redirects(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    headers: dict[str, str],
    max_hops: int = 5,
) -> httpx.Response:
    """Open a streaming response after validating every redirect hop."""
    current = url
    for hop in range(max_hops):
        _validate_source_url(current, enforce_private=hop > 0)
        request = client.build_request(method, current, headers=headers)
        response = await client.send(request, stream=True, follow_redirects=False)
        if response.status_code not in _REDIRECT_STATUSES:
            return response
        location = response.headers.get("location")
        await response.aclose()
        if not location:
            raise DownloadError(f"redirect {response.status_code} without Location header")
        current = str(httpx.URL(current).join(location))
    raise DownloadError("too many source redirects")


def _validate_source_url(url: str, *, enforce_private: bool) -> None:
    """Reject unsafe redirect targets without blocking explicit local sources."""
    parsed = httpx.URL(url)
    if parsed.scheme not in ("http", "https"):
        raise DownloadError(f"unsupported source URL scheme: {parsed.scheme!r}")
    host = (parsed.host or "").lower().strip("[]")
    if not host:
        raise DownloadError("source URL has no host")
    if not enforce_private or _allow_private_targets():
        return
    if host in _LOOPBACK_HOSTS or host in _METADATA_ADDRESSES:
        raise DownloadError(f"refusing to follow source redirect to internal host {host}")
    try:
        ip = ip_address(host)
    except ValueError:
        return
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        raise DownloadError(f"refusing to follow source redirect to internal address {host}")


def _allow_private_targets() -> bool:
    return environ.get("SLIPSTREAM_ALLOW_PRIVATE_TARGETS", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
