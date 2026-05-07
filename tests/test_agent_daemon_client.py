"""Agent <-> daemon HTTP client tests.

The daemon is a real FastAPI app; we use FastAPI's TestClient to route
requests through the ASGI app directly (no port binding required).

DaemonClient uses ``httpx.get/post`` module-level functions, so we patch
those in the daemon-client module to redirect through the TestClient.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from slipstream.agent.daemon_client import DaemonClient, DaemonUnreachable
from slipstream.daemon import app as daemon_app
from slipstream.daemon import DownloadJob
from slipstream.daemon import jobs as daemon_jobs
from slipstream.daemon import job_tasks as daemon_job_tasks
from slipstream.manifests.download import manifest_path_for


@pytest.fixture
def client() -> DaemonClient:
    """A DaemonClient wired to the in-process daemon via TestClient."""
    daemon_jobs.clear()
    daemon_job_tasks.clear()
    test_client = TestClient(daemon_app)

    def _get(url: str, **kwargs):
        path = url.replace("http://daemon", "")
        # Do not pass ``timeout=`` to Starlette's TestClient — deprecated (Starlette #1108).
        return test_client.get(path)

    def _post(url: str, **kwargs):
        path = url.replace("http://daemon", "")
        return test_client.post(path, json=kwargs.get("json"))

    with patch("slipstream.agent.daemon_client.httpx.get", side_effect=_get), \
         patch("slipstream.agent.daemon_client.httpx.post", side_effect=_post):
        yield DaemonClient(base_url="http://daemon")


def test_health_returns_expected_shape(client: DaemonClient) -> None:
    resp = client.health()
    assert resp["status"] == "ok"
    assert "download_dir" in resp


def test_models_endpoint_exposes_turbo_default() -> None:
    test_client = TestClient(daemon_app)
    resp = test_client.get("/models")
    assert resp.status_code == 200
    data = resp.json()
    assert data["default"] == "turbo"
    assert any(model["id"] == "turbo" for model in data["models"])


def test_dashboard_endpoint_serves_product_ui() -> None:
    test_client = TestClient(daemon_app)
    resp = test_client.get("/ui")
    assert resp.status_code == 200
    text = resp.text
    assert "Start Download" in text
    assert "Start Upload" in text
    assert "Configured Peers" in text
    assert "innerHTML" not in text


def test_list_downloads_initially_empty(client: DaemonClient) -> None:
    assert client.list_downloads() == []


def test_jobs_endpoint_includes_manifest_progress(tmp_path) -> None:
    daemon_jobs.clear()
    daemon_job_tasks.clear()
    output = tmp_path / "artifact.bin"
    manifest = {
        "version": 1,
        "url": "https://example.com/artifact.bin",
        "size": 100,
        "chunks": [
            {"index": 0, "start": 0, "end": 39, "status": "done"},
            {"index": 1, "start": 40, "end": 99, "status": "pending"},
        ],
    }
    path = manifest_path_for(output)
    path.write_text(json.dumps(manifest))
    daemon_jobs["j1"] = DownloadJob(
        id="j1",
        operation="download",
        url="https://example.com/artifact.bin",
        output=str(output),
        status="running",
        started_at=1.0,
        request={"url": "https://example.com/artifact.bin"},
    )

    resp = TestClient(daemon_app).get("/jobs")

    assert resp.status_code == 200
    jobs = resp.json()["jobs"]
    assert jobs[0]["progress"]["bytes_done"] == 40
    assert jobs[0]["progress"]["bytes_total"] == 100
    assert jobs[0]["progress"]["chunks_done"] == 1


def test_create_download_rejects_non_http(client: DaemonClient) -> None:
    with pytest.raises(DaemonUnreachable):
        client.create_download("ftp://example.com/x", mode="auto")


def test_create_download_accepts_valid_url(client: DaemonClient) -> None:
    job = client.create_download("https://example.com/big.bin", mode="direct", planner=True)
    assert job["operation"] == "download"
    assert job["status"] == "running"  # kicked off; not awaited


def test_create_download_sends_product_model() -> None:
    captured: dict = {}

    def _post(url: str, **kwargs):
        captured.update(kwargs.get("json") or {})
        request = httpx.Request("POST", url)
        return httpx.Response(200, request=request, json={"operation": "download"})

    with patch("slipstream.agent.daemon_client.httpx.post", side_effect=_post):
        client = DaemonClient(base_url="http://daemon")
        resp = client.create_download(
            "https://example.com/big.bin",
            product_model="balanced",
            probe_helpers=True,
        )

    assert resp["operation"] == "download"
    assert captured["product_model"] == "balanced"
    assert captured["probe_helpers"] is True


def test_list_peers_returns_list(client: DaemonClient) -> None:
    assert client.list_peers() == []


def test_cancel_unknown_download_raises(client: DaemonClient) -> None:
    with pytest.raises(DaemonUnreachable):
        client.cancel_download("missing")


def test_pause_resume_paused_job(client: DaemonClient) -> None:
    daemon_jobs["j1"] = DownloadJob(
        id="j1",
        operation="download",
        url="https://example.com/file.bin",
        output="/tmp/file.bin",
        status="paused",
        started_at=1.0,
        request={"url": "https://example.com/file.bin", "output": "/tmp/file.bin", "force": True},
        error="paused",
    )
    resumed = client.resume_download("j1")
    assert resumed["status"] == "running"
    assert resumed["request"]["force"] is True


def test_pause_download_posts() -> None:
    called: dict = {}

    def _post(url: str, **kwargs):
        called["url"] = url
        request = httpx.Request("POST", url)
        return httpx.Response(200, request=request, json={"id": "j1", "status": "pausing"})

    with patch("slipstream.agent.daemon_client.httpx.post", side_effect=_post):
        client = DaemonClient(base_url="http://daemon")
        resp = client.pause_download("j1")

    assert resp["status"] == "pausing"
    assert called["url"] == "http://daemon/downloads/j1/pause"


def test_create_upload_sends_planner_flag() -> None:
    captured: dict = {}

    def _post(url: str, **kwargs):
        captured.update(kwargs.get("json") or {})
        request = httpx.Request("POST", url)
        return httpx.Response(200, request=request, json={"operation": "upload"})

    with patch("slipstream.agent.daemon_client.httpx.post", side_effect=_post):
        client = DaemonClient(base_url="http://daemon")
        resp = client.create_upload("/tmp/file.bin", "https://example.com/up", planner=False)

    assert resp["operation"] == "upload"
    assert captured["planner"] is False


def test_add_peer_posts_payload() -> None:
    captured: dict = {}

    def _post(url: str, **kwargs):
        captured.update(kwargs.get("json") or {})
        request = httpx.Request("POST", url)
        return httpx.Response(200, request=request, json={"ok": True})

    with patch("slipstream.agent.daemon_client.httpx.post", side_effect=_post):
        client = DaemonClient(base_url="http://daemon")
        resp = client.add_peer("http://192.168.1.10:8001", secret="s", name="laptop")

    assert resp["ok"] is True
    assert captured == {"url": "http://192.168.1.10:8001", "secret": "s", "name": "laptop"}


def test_create_download_rejects_bad_mode(client: DaemonClient) -> None:
    with pytest.raises(DaemonUnreachable):
        client.create_download("https://example.com/x", mode="nonsense")


def test_unreachable_url_raises_daemonunreachable() -> None:
    # Real httpx talking to a port nothing is listening on.
    client = DaemonClient("http://127.0.0.1:1", timeout=0.5)
    with pytest.raises(DaemonUnreachable):
        client.health()
