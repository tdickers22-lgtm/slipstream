"""Thin HTTP client for the local slipstream-daemon.

The menubar agent uses this to poll transfer state and queue new transfers.
All calls are short-timeout and raise :class:`DaemonUnreachable` on any
network or HTTP error so the caller can render an offline state without
exception spam.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx

from ..daemon_auth import configured_daemon_token
from ..daemon_auth import normalize_daemon_url
from ..product import DEFAULT_PRODUCT_MODEL


class DaemonUnreachable(Exception):
    """Raised when the daemon does not respond within the timeout."""


class DaemonClient:
    """Synchronous client (the menubar event loop is not async)."""

    def __init__(self, base_url: str, timeout: float = 2.0, token: str | None = None) -> None:
        self.base_url = normalize_daemon_url(base_url)
        self.timeout = timeout
        self.token = token if token is not None else configured_daemon_token()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def _get(self, path: str) -> Any:
        try:
            r = httpx.get(
                f"{self.base_url}{path}", timeout=self.timeout, headers=self._headers()
            )
            r.raise_for_status()
            return r.json()
        except httpx.HTTPError as e:
            raise DaemonUnreachable(str(e)) from e

    def _post(self, path: str, payload: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
        try:
            r = httpx.post(
                f"{self.base_url}{path}",
                json=payload,
                timeout=timeout,
                headers=self._headers(),
            )
            r.raise_for_status()
            return r.json()
        except httpx.HTTPError as e:
            raise DaemonUnreachable(str(e)) from e

    def health(self) -> dict[str, Any]:
        return self._get("/health")

    def dashboard_url(self) -> str:
        """Return a dashboard URL with the token in a non-HTTP fragment."""
        return f"{self.base_url}/ui#token={quote(self.token or '', safe='')}"

    def list_downloads(self) -> list[dict[str, Any]]:
        data = self._get("/downloads")
        downloads = data.get("downloads", [])
        return downloads if isinstance(downloads, list) else []

    def list_peers(self) -> list[dict[str, Any]]:
        data = self._get("/peers")
        peers = data.get("peers", [])
        return peers if isinstance(peers, list) else []

    def discover_peers(self, timeout_s: float = 1.0) -> list[dict[str, Any]]:
        data = self._get(f"/peers/discover?timeout_s={timeout_s}")
        peers = data.get("peers", [])
        return peers if isinstance(peers, list) else []

    def create_download(
        self,
        url: str,
        mode: str = "auto",
        planner: bool = True,
        output: str | None = None,
        force: bool = False,
        receipt: bool = False,
        product_model: str = DEFAULT_PRODUCT_MODEL,
        probe_helpers: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "url": url,
            "mode": mode,
            "planner": planner,
            "force": force,
            "receipt": receipt,
            "product_model": product_model,
            "probe_helpers": probe_helpers,
        }
        if output:
            payload["output"] = output
        return self._post("/downloads", payload)

    def create_upload(
        self,
        file_path: str,
        url: str,
        mode: str = "auto",
        planner: bool = True,
        receipt: bool = False,
    ) -> dict[str, Any]:
        return self._post(
            "/uploads",
            {
                "file": file_path,
                "url": url,
                "mode": mode,
                "planner": planner,
                "receipt": receipt,
            },
        )

    def cancel_download(self, job_id: str) -> dict[str, Any]:
        return self._post(f"/downloads/{job_id}/cancel", {})

    def pause_download(self, job_id: str) -> dict[str, Any]:
        return self._post(f"/downloads/{job_id}/pause", {})

    def resume_download(self, job_id: str) -> dict[str, Any]:
        return self._post(f"/downloads/{job_id}/resume", {})

    def pair_peer(self, url: str, secret: str = "", name: str = "") -> dict[str, Any]:
        return self._post("/peers/pair", {"url": url, "secret": secret, "name": name})

    def add_peer(self, url: str, secret: str = "", name: str = "") -> dict[str, Any]:
        return self._post("/peers", {"url": url, "secret": secret, "name": name})
