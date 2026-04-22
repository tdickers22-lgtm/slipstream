"""Resolve a source URL: follow redirects and collect size/range metadata."""

from __future__ import annotations

import sys

import httpx

from ..errors import DownloadError
from ..models import SourceInfo


async def resolve_source(client: httpx.AsyncClient, url: str) -> SourceInfo:
    """Return size and range capability for ``url``.

    Issues a HEAD first. If the server omits size or ``Accept-Ranges``, falls
    back to a streamed 1-byte Range GET so a server that ignores Range cannot
    accidentally dump an entire body into memory.
    """
    try:
        head = await client.head(url, headers={"Accept-Encoding": "identity"})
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
        async with client.stream(
            "GET", url, headers={"Range": "bytes=0-0", "Accept-Encoding": "identity"}
        ) as probe:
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
    except httpx.HTTPError as e:
        raise DownloadError(f"range-probe GET failed: {e}") from e
