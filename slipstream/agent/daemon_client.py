"""Thin HTTP client for the local slipstream-daemon.

The menubar agent uses this to poll transfer state and queue new transfers.
All calls are short-timeout and raise :class:`DaemonUnreachable` on any
network or HTTP error so the caller can render an offline state without
exception spam.
"""

from __future__ import annotations

from typing import Any

import httpx


class DaemonUnreachable(Exception):
    """Raised when the daemon does not respond within the timeout."""


class DaemonClient:
    """Synchronous client (the menubar event loop is not async)."""

    def __init__(self, base_url: str, timeout: float = 2.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _get(self, path: str) -> Any:
        try:
            r = httpx.get(f"{self.base_url}{path}", timeout=self.timeout)
            r.raise_for_status()
            return r.json()
        except httpx.HTTPError as e:
            raise DaemonUnreachable(str(e)) from e

    def _post(self, path: str, payload: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
        try:
            r = httpx.post(f"{self.base_url}{path}", json=payload, timeout=timeout)
            r.raise_for_status()
            return r.json()
        except httpx.HTTPError as e:
            raise DaemonUnreachable(str(e)) from e

    def health(self) -> dict[str, Any]:
        return self._get("/health")

    def list_downloads(self) -> list[dict[str, Any]]:
        data = self._get("/downloads")
        downloads = data.get("downloads", [])
        return downloads if isinstance(downloads, list) else []

    def create_download(
        self,
        url: str,
        mode: str = "auto",
        planner: bool = True,
        output: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"url": url, "mode": mode, "planner": planner, "force": force}
        if output:
            payload["output"] = output
        return self._post("/downloads", payload)

    def create_upload(
        self,
        file_path: str,
        url: str,
        mode: str = "auto",
    ) -> dict[str, Any]:
        return self._post(
            "/uploads", {"file": file_path, "url": url, "mode": mode}
        )
