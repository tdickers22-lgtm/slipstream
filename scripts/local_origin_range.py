#!/usr/bin/env python3
"""Minimal local HTTP origin with Range + HEAD (stdlib only).

  ORIGIN_FILE=/path/to/file ORIGIN_PORT=19998 python3 scripts/local_origin_range.py

Used by shell snippets in README / docs for offline Slipstream tests.
"""
from __future__ import annotations

import os
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler


class H(BaseHTTPRequestHandler):
    path_ok = "/f.bin"

    def log_message(self, fmt: str, *args: object) -> None:
        pass

    def _file(self) -> str:
        return os.environ["ORIGIN_FILE"]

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
            with open(p, "rb") as f:
                data = f.read()
            self._send_headers(200, len(data))
            self.wfile.write(data)
            return
        spec = rng.split("=", 1)[1].strip()
        start_s, end_s = spec.split("-", 1)
        start = int(start_s) if start_s else 0
        end = int(end_s) if end_s else total - 1
        end = min(end, total - 1)
        length = end - start + 1
        with open(p, "rb") as f:
            f.seek(start)
            chunk = f.read(length)
        self._send_headers(206, len(chunk), start=start, total=total)
        self.wfile.write(chunk)


if __name__ == "__main__":
    port = int(os.environ.get("ORIGIN_PORT", "19999"))
    httpd = ThreadingHTTPServer(("127.0.0.1", port), H)
    httpd.serve_forever()
