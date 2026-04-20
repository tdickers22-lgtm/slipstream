"""Slipstream client: downloads a URL by fanning out ranged requests across helpers."""

import argparse
import asyncio
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

import httpx
from tqdm import tqdm


async def fetch_range(
    client: httpx.AsyncClient,
    helper: str,
    source_url: str,
    start: int,
    end: int,
    fd: int,
    secret: str,
    progress: tqdm,
) -> None:
    headers = {"Authorization": f"Bearer {secret}"} if secret else {}
    params = {"url": source_url, "start": start, "end": end}
    pos = start

    async with client.stream(
        "GET",
        f"{helper.rstrip('/')}/fetch",
        params=params,
        headers=headers,
        timeout=None,
    ) as r:
        r.raise_for_status()
        async for chunk in r.aiter_bytes(chunk_size=65536):
            os.pwrite(fd, chunk, pos)
            pos += len(chunk)
            progress.update(len(chunk))


async def download(url: str, output: Path, coordinator: str, secret: str) -> int:
    limits = httpx.Limits(max_connections=200, max_keepalive_connections=100)
    async with httpx.AsyncClient(limits=limits, follow_redirects=True, timeout=30.0) as probe:
        try:
            head = await probe.head(url, headers={"Accept-Encoding": "identity"})
            head.raise_for_status()
        except httpx.HTTPError as e:
            print(f"error: HEAD {url} failed: {e}", file=sys.stderr)
            return 2

        size = int(head.headers.get("content-length") or 0)
        accept_ranges = head.headers.get("accept-ranges", "").lower()
        if size <= 0:
            print("error: source did not return a content-length", file=sys.stderr)
            return 2
        if accept_ranges != "bytes":
            print(
                "warning: source did not advertise Accept-Ranges: bytes; trying anyway",
                file=sys.stderr,
            )

        try:
            r = await probe.get(f"{coordinator.rstrip('/')}/helpers", params={"destination": url})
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

        # Preallocate output file at full size so pwrite can seek into it.
        with open(output, "wb") as f:
            f.truncate(size)

        # Split the byte range evenly across helpers. Last helper absorbs remainder.
        chunk = size // n
        assignments = []
        for i, helper in enumerate(helpers):
            start = i * chunk
            end = (i + 1) * chunk - 1 if i < n - 1 else size - 1
            assignments.append((helper, start, end))

        fd = os.open(output, os.O_WRONLY)
        try:
            with tqdm(total=size, unit="B", unit_scale=True, unit_divisor=1024) as progress:
                tasks = [
                    fetch_range(probe, helper, url, start, end, fd, secret, progress)
                    for helper, start, end in assignments
                ]
                await asyncio.gather(*tasks)
        finally:
            os.close(fd)

        print(f"done: {output} ({size} bytes)")
        return 0


def default_output(url: str) -> Path:
    name = Path(urlparse(url).path).name
    return Path(name) if name else Path("download")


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
    args = p.parse_args()

    output = Path(args.output) if args.output else default_output(args.url)
    rc = asyncio.run(download(args.url, output, args.coordinator, args.secret))
    sys.exit(rc)


if __name__ == "__main__":
    main()
