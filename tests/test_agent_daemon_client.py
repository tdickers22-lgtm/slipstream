"""Agent <-> daemon HTTP client tests.

The daemon is a real FastAPI app; we use FastAPI's TestClient to route
requests through the ASGI app directly (no port binding required).

DaemonClient uses ``httpx.get/post`` module-level functions, so we patch
those in the daemon-client module to redirect through the TestClient.
"""

from __future__ import annotations

from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from slipstream.agent.daemon_client import DaemonClient, DaemonUnreachable
from slipstream.daemon import app as daemon_app
from slipstream.daemon import jobs as daemon_jobs


@pytest.fixture
def client() -> DaemonClient:
    """A DaemonClient wired to the in-process daemon via TestClient."""
    daemon_jobs.clear()
    test_client = TestClient(daemon_app)

    def _get(url: str, **kwargs):
        path = url.replace("http://daemon", "")
        # TestClient response has a close method and same .json/.status_code as httpx.
        return test_client.get(path, timeout=kwargs.get("timeout"))

    def _post(url: str, **kwargs):
        path = url.replace("http://daemon", "")
        return test_client.post(path, json=kwargs.get("json"), timeout=kwargs.get("timeout"))

    with patch("slipstream.agent.daemon_client.httpx.get", side_effect=_get), \
         patch("slipstream.agent.daemon_client.httpx.post", side_effect=_post):
        yield DaemonClient(base_url="http://daemon")


def test_health_returns_expected_shape(client: DaemonClient) -> None:
    resp = client.health()
    assert resp["status"] == "ok"
    assert "download_dir" in resp


def test_list_downloads_initially_empty(client: DaemonClient) -> None:
    assert client.list_downloads() == []


def test_create_download_rejects_non_http(client: DaemonClient) -> None:
    with pytest.raises(DaemonUnreachable):
        client.create_download("ftp://example.com/x", mode="auto")


def test_create_download_accepts_valid_url(client: DaemonClient) -> None:
    job = client.create_download("https://example.com/big.bin", mode="direct", planner=True)
    assert job["operation"] == "download"
    assert job["status"] == "running"  # kicked off; not awaited


def test_create_download_rejects_bad_mode(client: DaemonClient) -> None:
    with pytest.raises(DaemonUnreachable):
        client.create_download("https://example.com/x", mode="nonsense")


def test_unreachable_url_raises_daemonunreachable() -> None:
    # Real httpx talking to a port nothing is listening on.
    client = DaemonClient("http://127.0.0.1:1", timeout=0.5)
    with pytest.raises(DaemonUnreachable):
        client.health()
