"""Cache-aware helper probing and planner lane modeling."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from pathlib import Path

import httpx

from slipstream import helper as helper_module
from slipstream.models import HelperProbe
from slipstream.planner.core import helper_lane_from_probe
from slipstream.planner.models import LaneKind
from slipstream.probes.helpers import probe_helper


def test_probe_helper_marks_cache_hit() -> None:
    payload = b"x" * 4096

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/helper/health":
            return httpx.Response(200, request=request, json={"status": "ok", "region": "iad"})
        if request.url.path == "/helper/cache":
            return httpx.Response(
                200,
                request=request,
                json={
                    "hit": True,
                    "bytes": len(payload),
                    "sha256": "abc",
                    "content_identity": "cid",
                },
            )
        if request.url.path == "/helper/probe":
            return httpx.Response(
                200,
                request=request,
                json={
                    "bytes": len(payload),
                    "throughput_mbps": 500.0,
                    "first_byte_ms": 3.0,
                    "region": "iad",
                },
            )
        if request.url.path == "/helper/fetch":
            return httpx.Response(200, request=request, content=payload)
        return httpx.Response(404, request=request)

    async def go() -> HelperProbe:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, base_url="http://mesh") as client:
            return await probe_helper(
                client,
                "http://mesh/helper",
                "https://origin.example/file",
                len(payload),
                "",
                len(payload),
            )

    probe = asyncio.run(go())
    assert probe.ok
    assert probe.probe_bytes == len(payload)
    assert probe.cache_hit
    assert probe.cache_bytes == len(payload)
    assert probe.cache_sha256 == "abc"
    assert probe.cache_content_identity == "cid"


def test_cache_probe_becomes_cache_lane() -> None:
    lane = helper_lane_from_probe(
        HelperProbe(
            url="https://helper.example",
            ok=True,
            probe_mbps=900.0,
            fetch_rtt_ms=4.0,
            cache_hit=True,
        )
    )

    assert lane.kind == LaneKind.CACHE
    assert lane.trust_level == "helper-cache"
    assert "cache-hit" in lane.tags


def test_cached_entry_rejects_validator_mismatch(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(helper_module, "CACHE_DIR", tmp_path)
    url = "https://origin.example/file.bin"
    payload = b"cached"
    data_path, meta_path = helper_module._cache_paths(url, 0, len(payload) - 1)
    data_path.parent.mkdir(parents=True)
    data_path.write_bytes(payload)
    meta_path.write_text(
        json.dumps(
            {
                "url": url,
                "start": 0,
                "end": len(payload) - 1,
                "size": len(payload),
                "content_range": f"bytes 0-{len(payload) - 1}/{len(payload)}",
                "sha256": hashlib.sha256(payload).hexdigest(),
                "etag": '"old"',
                "last_modified": "Wed, 22 Apr 2026 00:00:00 GMT",
                "expires_at": time.time() + 60,
            }
        )
    )

    assert helper_module._cached_entry(url, 0, len(payload) - 1, etag='"old"')
    assert helper_module._cached_entry(url, 0, len(payload) - 1, etag='"new"') is None


def test_cacheable_requires_validator_unless_opted_into_unvalidated_public(
    monkeypatch,
) -> None:
    monkeypatch.setattr(helper_module, "CACHE_UNVALIDATED_PUBLIC", False)
    headers = httpx.Headers({"cache-control": "public, max-age=3600"})

    assert not helper_module._is_cacheable("https://origin.example/file.bin", headers)

    headers["etag"] = '"v1"'
    assert helper_module._is_cacheable("https://origin.example/file.bin", headers)
