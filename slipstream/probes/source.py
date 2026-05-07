"""Resolve a source URL: follow redirects and collect size/range metadata."""

from __future__ import annotations

import sys
from ipaddress import ip_address
from os import environ

import httpx

from ..errors import DownloadError
from ..models import SourceInfo

_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_LOOPBACK_HOSTS = {"localhost", "0.0.0.0"}
_METADATA_ADDRESSES = {"169.254.169.254", "fd00:ec2::254"}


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
            final_url, size, supports_ranges = await _range_source_probe(client, url, 0, False)
        except DownloadError:
            raise DownloadError(f"HEAD failed for {url}: {e}") from e
        if size <= 0:
            raise DownloadError("source did not return a usable size")
        return SourceInfo(
            final_url=final_url,
            size=size,
            supports_ranges=supports_ranges,
        )

    final_url = str(head.url)
    size = int(head.headers.get("content-length") or 0)
    supports_ranges = head.headers.get("accept-ranges", "").lower() == "bytes"
    etag = head.headers.get("etag")
    last_modified = head.headers.get("last-modified")
    cache_control = head.headers.get("cache-control")

    if size <= 0 or not supports_ranges:
        _, size, supports_ranges = await _range_source_probe(
            client, final_url, size, supports_ranges
        )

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
) -> tuple[str, int, bool]:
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
            if probe.status_code == 206:
                ranges = True
                size = known_size
                cr = probe.headers.get("content-range", "")
                if "/" in cr:
                    total = cr.rsplit("/", 1)[-1].strip()
                    if total.isdigit():
                        size = int(total)
                return final_url, size, ranges
            if probe.status_code == 200 and known_size <= 0:
                return final_url, int(probe.headers.get("content-length") or 0), known_ranges
            return final_url, known_size, known_ranges
        finally:
            await probe.aclose()
    except httpx.HTTPError as e:
        raise DownloadError(f"range-probe GET failed: {e}") from e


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
