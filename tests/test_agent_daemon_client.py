"""Agent <-> daemon HTTP client tests.

The daemon is a real FastAPI app; we use FastAPI's TestClient to route
requests through the ASGI app directly (no port binding required).

DaemonClient uses ``httpx.get/post`` module-level functions, so we patch
those in the daemon-client module to redirect through the TestClient.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

import slipstream.daemon as daemon_module
from slipstream.agent.daemon_client import DaemonClient, DaemonUnreachable
from slipstream.daemon import app as daemon_app
from slipstream.daemon import DownloadJob
from slipstream.daemon import jobs as daemon_jobs
from slipstream.daemon import job_tasks as daemon_job_tasks
from slipstream.errors import DownloadError
from slipstream.manifests.download import manifest_path_for
from slipstream.peers.auth import PeerCredential


TEST_DAEMON_TOKEN = "test-daemon-token-that-is-longer-than-32-bytes"
AUTH_HEADERS = {"Authorization": f"Bearer {TEST_DAEMON_TOKEN}"}


@pytest.fixture(autouse=True)
def daemon_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SLIPSTREAM_DAEMON_TOKEN", TEST_DAEMON_TOKEN)


@pytest.fixture
def client() -> DaemonClient:
    """A DaemonClient wired to the in-process daemon via TestClient."""
    daemon_jobs.clear()
    daemon_job_tasks.clear()
    test_client = TestClient(daemon_app)

    def _get(url: str, **kwargs):
        path = url.replace("http://localhost:8765", "")
        # Do not pass ``timeout=`` to Starlette's TestClient — deprecated (Starlette #1108).
        return test_client.get(path, headers=kwargs.get("headers"))

    def _post(url: str, **kwargs):
        path = url.replace("http://localhost:8765", "")
        return test_client.post(path, json=kwargs.get("json"), headers=kwargs.get("headers"))

    with patch("slipstream.agent.daemon_client.httpx.get", side_effect=_get), \
         patch("slipstream.agent.daemon_client.httpx.post", side_effect=_post):
        yield DaemonClient(base_url="http://localhost:8765")


def test_health_returns_expected_shape(client: DaemonClient) -> None:
    resp = client.health()
    assert resp["status"] == "ok"
    assert "download_dir" in resp


def test_dashboard_url_passes_token_in_fragment() -> None:
    client = DaemonClient("http://127.0.0.1:8765", token="token with spaces")

    assert client.dashboard_url() == (
        "http://127.0.0.1:8765/ui#token=token%20with%20spaces"
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:8765",
        "http://attacker.example:8765",
        "http://user@127.0.0.1:8765",
        "http://127.0.0.1:8765/path",
    ],
)
def test_daemon_client_never_sends_token_to_non_loopback_url(url: str) -> None:
    with pytest.raises(ValueError, match="loopback HTTP"):
        DaemonClient(url, token=TEST_DAEMON_TOKEN)


def test_sensitive_endpoints_require_daemon_token() -> None:
    test_client = TestClient(daemon_app)

    missing = test_client.get("/health")
    wrong = test_client.get("/health", headers={"Authorization": "Bearer wrong"})
    accepted = test_client.get("/health", headers=AUTH_HEADERS)

    assert missing.status_code == 401
    assert missing.headers["www-authenticate"] == "Bearer"
    assert wrong.status_code == 401
    assert accepted.status_code == 200


def test_api_rejects_untrusted_host_and_origin() -> None:
    test_client = TestClient(daemon_app)

    untrusted_host = test_client.get(
        "/health", headers={**AUTH_HEADERS, "Host": "attacker.example"}
    )
    untrusted_origin = test_client.get(
        "/health", headers={**AUTH_HEADERS, "Origin": "https://attacker.example"}
    )
    extension_origin = test_client.get(
        "/health", headers={**AUTH_HEADERS, "Origin": "chrome-extension://extension-id"}
    )

    assert untrusted_host.status_code == 400
    assert untrusted_origin.status_code == 403
    assert extension_origin.status_code == 200
    assert extension_origin.headers["access-control-allow-origin"] == (
        "chrome-extension://extension-id"
    )


def test_extension_cors_preflight_is_allowed_without_exposing_other_origins() -> None:
    test_client = TestClient(daemon_app)
    extension_origin = "chrome-extension://extension-id"

    allowed = test_client.options(
        "/downloads",
        headers={
            "Origin": extension_origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    denied = test_client.options(
        "/downloads",
        headers={"Origin": "https://attacker.example"},
    )

    assert allowed.status_code == 204
    assert allowed.headers["access-control-allow-origin"] == extension_origin
    assert denied.status_code == 403


def test_models_endpoint_exposes_balanced_default() -> None:
    test_client = TestClient(daemon_app)
    resp = test_client.get("/models")
    assert resp.status_code == 200
    data = resp.json()
    assert data["default"] == "balanced"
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

    resp = TestClient(daemon_app).get("/jobs", headers=AUTH_HEADERS)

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


def test_create_download_preflight_rejects_unreadable_source() -> None:
    daemon_jobs.clear()
    daemon_job_tasks.clear()
    test_client = TestClient(daemon_app)
    preflight = AsyncMock(side_effect=DownloadError("HEAD failed"))

    with patch("slipstream.daemon.resolve_source", preflight):
        resp = test_client.post(
            "/downloads",
            json={"url": "https://example.com/private.bin", "preflight": True},
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 400
    assert "source preflight failed" in resp.json()["detail"]
    assert daemon_jobs == {}


def test_create_download_preflight_accepts_readable_source() -> None:
    daemon_jobs.clear()
    daemon_job_tasks.clear()
    test_client = TestClient(daemon_app)
    preflight = AsyncMock(return_value=object())

    async def _download(*args, **kwargs):
        return 0

    with patch("slipstream.daemon.resolve_source", preflight), \
         patch("slipstream.daemon.download", side_effect=_download):
        resp = test_client.post(
            "/downloads",
            json={"url": "https://example.com/public.bin", "preflight": True},
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 200
    assert resp.json()["operation"] == "download"
    assert preflight.await_count == 1


def test_create_download_sends_product_model() -> None:
    captured: dict = {}

    def _post(url: str, **kwargs):
        captured.update(kwargs.get("json") or {})
        request = httpx.Request("POST", url)
        return httpx.Response(200, request=request, json={"operation": "download"})

    with patch("slipstream.agent.daemon_client.httpx.post", side_effect=_post):
        client = DaemonClient(base_url="http://localhost:8765")
        resp = client.create_download(
            "https://example.com/big.bin",
            product_model="balanced",
            probe_helpers=True,
        )

    assert resp["operation"] == "download"
    assert captured["product_model"] == "balanced"
    assert captured["probe_helpers"] is True


def test_create_download_defaults_to_balanced_model() -> None:
    captured: dict = {}

    def _post(url: str, **kwargs):
        captured.update(kwargs.get("json") or {})
        request = httpx.Request("POST", url)
        return httpx.Response(200, request=request, json={"operation": "download"})

    with patch("slipstream.agent.daemon_client.httpx.post", side_effect=_post):
        DaemonClient(base_url="http://localhost:8765").create_download(
            "https://example.com/big.bin"
        )

    assert captured["product_model"] == "balanced"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("chunk_size", -1),
        ("chunk_size", 0),
        ("probe_bytes", 0),
        ("max_helpers", -1),
        ("max_helpers", 33),
    ],
)
def test_download_request_rejects_unsafe_numeric_values(field: str, value: int) -> None:
    daemon_jobs.clear()
    response = TestClient(daemon_app).post(
        "/downloads",
        headers=AUTH_HEADERS,
        json={"url": "https://example.com/file.bin", field: value},
    )

    assert response.status_code == 422
    assert daemon_jobs == {}


@pytest.mark.parametrize(
    ("field", "value"),
    [("chunk_size", -1), ("chunk_size", 0), ("probe_bytes", 0), ("max_helpers", -1)],
)
def test_upload_request_rejects_unsafe_numeric_values(
    tmp_path, field: str, value: int
) -> None:
    upload = tmp_path / "upload.bin"
    upload.write_bytes(b"content")
    response = TestClient(daemon_app).post(
        "/uploads",
        headers=AUTH_HEADERS,
        json={"file": str(upload), "url": "https://example.com/upload", field: value},
    )

    assert response.status_code == 422


def test_download_output_is_confined_to_configured_root(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "downloads"
    monkeypatch.setattr(daemon_module, "DEFAULT_DOWNLOAD_DIR", root)

    escaped = TestClient(daemon_app).post(
        "/downloads",
        headers=AUTH_HEADERS,
        json={"url": "https://example.com/file.bin", "output": str(tmp_path / "outside.bin")},
    )

    assert escaped.status_code == 400
    assert "output must be inside" in escaped.json()["detail"]


def test_job_payload_redacts_credentials_and_upload_headers() -> None:
    daemon_jobs.clear()
    secret_url = "https://user:password@example.com/upload?signature=secret"
    daemon_jobs["upload-1"] = DownloadJob(
        id="upload-1",
        operation="upload",
        url=secret_url,
        output="/tmp/file.bin",
        status="paused",
        started_at=1.0,
        request={
            "file": "/tmp/file.bin",
            "url": secret_url,
            "upload_header": ["Authorization: Bearer upload-secret"],
            "force": False,
        },
    )

    response = TestClient(daemon_app).get("/jobs", headers=AUTH_HEADERS)
    serialized = json.dumps(response.json())

    assert response.status_code == 200
    assert "password" not in serialized
    assert "upload-secret" not in serialized
    assert "signature=secret" not in serialized
    assert response.json()["jobs"][0]["request"]["upload_header"] == ["<redacted>"]


def test_peer_listing_does_not_return_secrets() -> None:
    credential = PeerCredential(url="http://peer:8001", secret="peer-secret", name="peer")

    with patch("slipstream.daemon.load_credentials", return_value=[credential]):
        response = TestClient(daemon_app).get("/peers", headers=AUTH_HEADERS)

    peer = response.json()["peers"][0]
    assert peer == {"url": "http://peer:8001", "name": "peer", "has_secret": True}
    assert "peer-secret" not in response.text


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


def test_cancel_paused_job_changes_terminal_status(client: DaemonClient) -> None:
    daemon_jobs["paused-1"] = DownloadJob(
        id="paused-1",
        operation="download",
        url="https://example.com/file.bin",
        output="/tmp/file.bin",
        status="paused",
        started_at=1.0,
        request={"url": "https://example.com/file.bin"},
        error="paused",
    )

    cancelled = client.cancel_download("paused-1")

    assert cancelled["status"] == "cancelled"
    assert cancelled["return_code"] == 130
    assert cancelled["finished_at"] is not None


def test_pause_download_posts() -> None:
    called: dict = {}

    def _post(url: str, **kwargs):
        called["url"] = url
        request = httpx.Request("POST", url)
        return httpx.Response(200, request=request, json={"id": "j1", "status": "pausing"})

    with patch("slipstream.agent.daemon_client.httpx.post", side_effect=_post):
        client = DaemonClient(base_url="http://localhost:8765")
        resp = client.pause_download("j1")

    assert resp["status"] == "pausing"
    assert called["url"] == "http://localhost:8765/downloads/j1/pause"


def test_create_upload_sends_planner_flag() -> None:
    captured: dict = {}

    def _post(url: str, **kwargs):
        captured.update(kwargs.get("json") or {})
        request = httpx.Request("POST", url)
        return httpx.Response(200, request=request, json={"operation": "upload"})

    with patch("slipstream.agent.daemon_client.httpx.post", side_effect=_post):
        client = DaemonClient(base_url="http://localhost:8765")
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
        client = DaemonClient(base_url="http://localhost:8765")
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
