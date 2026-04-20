"""Slipstream client: downloads a URL by fanning out ranged requests across helpers."""

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx
from tqdm import tqdm


class DownloadError(Exception):
    pass


def safe_filename(url: str) -> str:
    """Derive a filename from a URL, stripped of path traversal components."""
    name = Path(urlparse(url).path).name
    name = name.strip().replace("\x00", "").lstrip(".")
    if not name or "/" in name or os.sep in name:
        return "download"
    return name


async def resolve_source(
    client: httpx.AsyncClient, url: str
) -> tuple[str, int]:
    """Follow redirects, return (final_url, content_length).

    Falls back to a `Range: bytes=0-0` GET when HEAD omits Content-Length,
    which is common on servers fronted by caches that don't set it on HEAD.
    """
    try:
        head = await client.head(url, headers={"Accept-Encoding": "identity"})
        head.raise_for_status()
    except httpx.HTTPError as e:
        raise DownloadError(f"HEAD failed for {url}: {e}") from e

    final_url = str(head.url)
    size = int(head.headers.get("content-length") or 0)
    accept_ranges = head.headers.get("accept-ranges", "").lower()

    if size <= 0:
        try:
            probe = await client.get(
                final_url,
                headers={"Range": "bytes=0-0", "Accept-Encoding": "identity"},
            )
        except httpx.HTTPError as e:
            raise DownloadError(f"range-probe GET failed: {e}") from e
        cr = probe.headers.get("content-range", "")
        if "/" in cr:
            total = cr.rsplit("/", 1)[-1].strip()
            if total.isdigit():
                size = int(total)
        if probe.status_code == 206:
            accept_ranges = "bytes"

    if size <= 0:
        raise DownloadError("source did not return a usable size")

    if accept_ranges != "bytes":
        print(
            "warning: source did not advertise Accept-Ranges: bytes; attempting anyway",
            file=sys.stderr,
        )

    return final_url, size


async def fetch_range(
    client: httpx.AsyncClient,
    helper: str,
    source_url: str,
    start: int,
    end: int,
    fd: int,
    secret: str,
    progress: tqdm,
    max_attempts: int = 3,
) -> None:
    """Fetch one byte-range through a helper, writing to fd at the correct offset.

    Retries transient errors with backoff. pwrite is idempotent at the same
    offset, so a restart just overwrites bytes we already wrote with the same
    bytes from the source (byte ranges are stable).
    """
    expected = end - start + 1
    headers = {"Authorization": f"Bearer {secret}"} if secret else {}
    params = {"url": source_url, "start": start, "end": end}

    last_err: Optional[Exception] = None
    for attempt in range(max_attempts):
        received = 0
        pos = start
        # If retrying, rewind the progress bar by whatever we wrote last time.
        attempt_progress_start = progress.n
        try:
            async with client.stream(
                "GET",
                f"{helper.rstrip('/')}/fetch",
                params=params,
                headers=headers,
                timeout=httpx.Timeout(connect=15.0, read=120.0, write=60.0, pool=15.0),
            ) as r:
                r.raise_for_status()
                async for chunk in r.aiter_bytes(chunk_size=65536):
                    os.pwrite(fd, chunk, pos)
                    pos += len(chunk)
                    received += len(chunk)
                    progress.update(len(chunk))

            if received != expected:
                raise DownloadError(
                    f"short read from {helper}: got {received} of {expected} bytes"
                )
            return
        except (httpx.HTTPError, DownloadError, OSError) as e:
            last_err = e
            # Un-count anything this attempt put on the progress bar.
            progress.update(attempt_progress_start - progress.n)
            if attempt == max_attempts - 1:
                break
            await asyncio.sleep(0.5 * (2**attempt))

    raise DownloadError(f"helper {helper} failed after {max_attempts} attempts: {last_err}")


async def download(
    url: str,
    output: Path,
    coordinator: str,
    secret: str,
    force: bool,
) -> int:
    if output.exists() and not force:
        print(
            f"error: {output} already exists; pass --force to overwrite",
            file=sys.stderr,
        )
        return 2

    limits = httpx.Limits(max_connections=200, max_keepalive_connections=100)
    async with httpx.AsyncClient(
        limits=limits, follow_redirects=True, timeout=30.0
    ) as probe:
        try:
            final_url, size = await resolve_source(probe, url)
        except DownloadError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2

        try:
            r = await probe.get(
                f"{coordinator.rstrip('/')}/helpers",
                params={"destination": final_url},
            )
            r.raise_for_status()
            helpers = r.json().get("helpers", [])
        except (httpx.HTTPError, ValueError) as e:
            print(f"error: coordinator query failed: {e}", file=sys.stderr)
            return 2

        if not helpers:
            print("error: coordinator returned no helpers", file=sys.stderr)
            return 2

        n = len(helpers)
        mb = size / 1e6
        print(f"downloading {mb:.1f} MB via {n} helper{'s' if n != 1 else ''}")

        # Write to a .part file and rename on success, so the destination path
        # never holds a truncated or corrupt file.
        tmp = output.with_suffix(output.suffix + ".part")
        with open(tmp, "wb") as f:
            f.truncate(size)

        chunk = size // n
        assignments = []
        for i, helper in enumerate(helpers):
            start = i * chunk
            end = (i + 1) * chunk - 1 if i < n - 1 else size - 1
            assignments.append((helper, start, end))

        fd = os.open(tmp, os.O_WRONLY)
        try:
            with tqdm(total=size, unit="B", unit_scale=True, unit_divisor=1024) as progress:
                tasks = [
                    fetch_range(probe, helper, final_url, start, end, fd, secret, progress)
                    for helper, start, end in assignments
                ]
                try:
                    await asyncio.gather(*tasks)
                except DownloadError as e:
                    print(f"\nerror: {e}", file=sys.stderr)
                    os.close(fd)
                    tmp.unlink(missing_ok=True)
                    return 1
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

        tmp.replace(output)
        print(f"done: {output} ({size} bytes)")
        return 0


def main() -> None:
    p = argparse.ArgumentParser(
        prog="slipstream",
        description="Download a file by fanning out ranged fetches across helper nodes.",
    )
    p.add_argument("url", help="source URL to download")
    p.add_argument("-o", "--output", help="output path (default: filename from URL)")
    p.add_argument(
        "-c",
        "--coordinator",
        default=os.environ.get("SLIPSTREAM_COORDINATOR", "http://localhost:8000"),
        help="coordinator base URL (env: SLIPSTREAM_COORDINATOR)",
    )
    p.add_argument(
        "-s",
        "--secret",
        default=os.environ.get("SLIPSTREAM_SECRET", ""),
        help="shared secret for helper auth (env: SLIPSTREAM_SECRET)",
    )
    p.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="overwrite output if it already exists",
    )
    args = p.parse_args()

    parsed = urlparse(args.url)
    if parsed.scheme not in ("http", "https"):
        print(f"error: unsupported URL scheme {parsed.scheme!r}", file=sys.stderr)
        sys.exit(2)
    if not parsed.hostname:
        print("error: URL has no host", file=sys.stderr)
        sys.exit(2)

    output = Path(args.output) if args.output else Path(safe_filename(args.url))

    try:
        rc = asyncio.run(download(args.url, output, args.coordinator, args.secret, args.force))
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        # Best-effort cleanup of the .part file.
        tmp = output.with_suffix(output.suffix + ".part")
        tmp.unlink(missing_ok=True)
        sys.exit(130)
    sys.exit(rc)


if __name__ == "__main__":
    main()
