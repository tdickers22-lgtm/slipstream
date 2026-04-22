#!/usr/bin/env python3
"""Minimal local HTTP origin with Range + HEAD (stdlib only).

  ORIGIN_FILE=/path/to/file ORIGIN_PORT=19998 python3 scripts/local_origin_range.py

Used by shell snippets in README / docs for offline Slipstream tests.

Asymmetric demo (models "helper has a better path to origin than the client")::

  ORIGIN_SLOW_PATH_BPS=500000

Throttle non-helper Range GETs to ~500 Kbps. Requests that include
``X-Slipstream-Helper: 1`` are not throttled. Real deployments get the same
effect when the helper is near the origin and the client is not; this harness
uses a header instead of real routing.
"""
from __future__ import annotations

import os
import time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

# Must match slipstream.constants.HELPER_UPSTREAM_HINT_* (stdlib-only script).
_HELPER_HINT = "X-Slipstream-Helper"
_HELPER_VALUE = "1"
_STREAM_CHUNK_BYTES = 64 * 1024


class H(BaseHTTPRequestHandler):
    path_ok = "/f.bin"

    def log_message(self, fmt: str, *args: object) -> None:
        pass

    def _file(self) -> str:
        return os.environ["ORIGIN_FILE"]

    def _slow_path_bps(self) -> int:
        v = os.environ.get("ORIGIN_SLOW_PATH_BPS", "0").strip()
        if not v:
            return 0
        try:
            return max(0, int(v))
        except ValueError:
            return 0

    def _is_helper_upstream(self) -> bool:
        return self.headers.get(_HELPER_HINT, "").strip() == _HELPER_VALUE

    def _write_file_body(self, fh, length: int) -> None:
        """Write a bounded file slice, optionally paced for non-helper clients.

        Streaming avoids loading large local fixtures into memory. Pacing is
        applied after writes so first-byte latency still reflects the server.
        """
        bps = self._slow_path_bps()
        throttle = bps > 0 and not self._is_helper_upstream()
        chunk_size = min(_STREAM_CHUNK_BYTES, max(1024, bps // 100)) if throttle else _STREAM_CHUNK_BYTES
        remaining = length
        sent = 0
        started = time.perf_counter()
        while remaining > 0:
            data = fh.read(min(chunk_size, remaining))
            if not data:
                break
            self.wfile.write(data)
            sent += len(data)
            remaining -= len(data)
            if throttle:
                target_elapsed = sent / bps
                elapsed = time.perf_counter() - started
                if target_elapsed > elapsed:
                    time.sleep(target_elapsed - elapsed)

    def _send_headers(
        self, code: int, length: int, start: int | None = None, total: int | None = None
    ) -> None:
        self.send_response(code)
        self.send_header("Accept-Ranges", "bytes")
        if start is not None and total is not None:
            self.send_header("Content-Range", f"bytes {start}-{start + length - 1}/{total}")
            self.send_header("Content-Length", str(length))
        else:
            self.send_header("Content-Length", str(length))
        self.end_headers()

    def do_HEAD(self) -> None:
        if self.path != self.path_ok:
            self.send_error(404)
            return
        p = self._file()
        size = os.path.getsize(p)
        self.send_response(200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(size))
        self.end_headers()

    def do_GET(self) -> None:
        if self.path != self.path_ok:
            self.send_error(404)
            return
        p = self._file()
        total = os.path.getsize(p)
        rng = self.headers.get("Range")
        if not rng or not rng.startswith("bytes="):
            self._send_headers(200, total)
            with open(p, "rb") as f:
                self._write_file_body(f, total)
            return
        try:
            spec = rng.split("=", 1)[1].strip()
            if "," in spec:
                raise ValueError("multiple ranges are not supported")
            start_s, end_s = spec.split("-", 1)
            if start_s:
                start = int(start_s)
                end = int(end_s) if end_s else total - 1
            else:
                suffix = int(end_s)
                if suffix <= 0:
                    raise ValueError("empty suffix range")
                start = max(total - suffix, 0)
                end = total - 1
        except (IndexError, ValueError):
            self.send_error(400, "invalid Range header")
            return
        if start < 0 or end < start:
            self.send_error(400, "invalid Range header")
            return
        if start >= total:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{total}")
            self.end_headers()
            return
        end = min(end, total - 1)
        length = end - start + 1
        with open(p, "rb") as f:
            f.seek(start)
            self._send_headers(206, length, start=start, total=total)
            self._write_file_body(f, length)


if __name__ == "__main__":
    port = int(os.environ.get("ORIGIN_PORT", "19999"))
    httpd = ThreadingHTTPServer(("127.0.0.1", port), H)
    httpd.serve_forever()
