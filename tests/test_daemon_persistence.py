from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

import slipstream.daemon as daemon_module
from slipstream.daemon import DownloadJob, app, job_tasks, jobs
from slipstream.daemon_store import DaemonJobStore
from slipstream.manifests.download import part_path_for


TOKEN = "daemon-persistence-test-token-longer-than-32-bytes"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(autouse=True)
def isolated_daemon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    jobs.clear()
    job_tasks.clear()
    daemon_module._job_store = None
    monkeypatch.setenv("SLIPSTREAM_DAEMON_TOKEN", TOKEN)
    monkeypatch.setenv("SLIPSTREAM_DAEMON_DB", str(tmp_path / "daemon.sqlite3"))
    monkeypatch.setattr(daemon_module, "DEFAULT_DOWNLOAD_DIR", tmp_path / "downloads")
    yield
    jobs.clear()
    job_tasks.clear()
    daemon_module._job_store = None


def test_prepare_abort_never_starts_and_persists_no_url_secret(tmp_path: Path) -> None:
    preflight = AsyncMock(return_value=None)
    transfer = AsyncMock(return_value=0)
    secret_url = "https://example.test/file.bin?signature=super-secret"

    with (
        patch("slipstream.daemon._preflight_download_url", preflight),
        patch("slipstream.daemon.download", transfer),
        TestClient(app) as client,
    ):
        prepared = client.post(
            "/downloads/prepare",
            headers=HEADERS,
            json={"url": secret_url, "output": "file.bin"},
        )
        assert prepared.status_code == 200
        reservation = prepared.json()
        assert reservation["status"] == "reserved"
        assert transfer.await_count == 0

        aborted = client.delete(
            f"/downloads/{reservation['id']}/reservation", headers=HEADERS
        )
        assert aborted.status_code == 200
        assert aborted.json()["status"] == "cancelled"
        assert transfer.await_count == 0

    database = tmp_path / "daemon.sqlite3"
    assert b"super-secret" not in database.read_bytes()
    stored = DaemonJobStore(database).load(limit=10)[0]
    assert stored["recoverable"] is False
    assert "super-secret" not in stored["url"]
    assert "super-secret" not in stored["request"]["url"]


def test_prepare_rejects_existing_output_before_browser_cancellation(
    tmp_path: Path,
) -> None:
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    (downloads / "file.bin").write_bytes(b"existing")
    preflight = AsyncMock(return_value=None)

    with patch("slipstream.daemon._preflight_download_url", preflight):
        response = TestClient(app).post(
            "/downloads/prepare",
            headers=HEADERS,
            json={"url": "https://example.test/file.bin", "output": "file.bin"},
        )

    assert response.status_code == 409
    assert jobs == {}
    assert preflight.await_count == 0


def test_persistent_upload_job_drops_authorization_headers(tmp_path: Path) -> None:
    store = DaemonJobStore(tmp_path / "journal.sqlite3")
    daemon_module._job_store = store
    secret = "upload-bearer-secret"
    job = DownloadJob(
        id="upload-private",
        operation="upload",
        url="https://uploads.example.test/file.bin",
        output=str(tmp_path / "file.bin"),
        status="paused",
        started_at=time.time(),
        request={
            "file": str(tmp_path / "file.bin"),
            "url": "https://uploads.example.test/file.bin",
            "upload_header": [f"Authorization: Bearer {secret}"],
        },
    )

    daemon_module._persist_job(job)

    assert secret.encode() not in store.path.read_bytes()
    restored = store.load(limit=10)[0]
    assert restored["request"]["upload_header"] == []
    assert restored["recoverable"] is False


def test_commit_threads_expected_sha256_and_records_nonzero_failure() -> None:
    digest = "A" * 64
    preflight = AsyncMock(return_value=None)
    transfer = AsyncMock(return_value=7)

    with (
        patch("slipstream.daemon._preflight_download_url", preflight),
        patch("slipstream.daemon.download", transfer),
        TestClient(app) as client,
    ):
        prepared = client.post(
            "/downloads/prepare",
            headers=HEADERS,
            json={
                "url": "https://example.test/file.bin",
                "output": "file.bin",
                "expected_sha256": digest,
            },
        ).json()
        committed = client.post(f"/downloads/{prepared['id']}/commit", headers=HEADERS)
        assert committed.status_code == 200

        deadline = time.monotonic() + 2
        job = committed.json()
        while job["status"] == "running" and time.monotonic() < deadline:
            time.sleep(0.01)
            job = client.get(f"/jobs/{prepared['id']}", headers=HEADERS).json()

        assert job["status"] == "failed"
        assert job["return_code"] == 7
        assert job["error"] == "download failed with exit code 7"
        assert transfer.await_args.kwargs["expected_sha256"] == digest.lower()

        # Commit is idempotent, so a lost HTTP response cannot duplicate work.
        retried = client.post(f"/downloads/{prepared['id']}/commit", headers=HEADERS)
        assert retried.status_code == 200
        assert transfer.await_count == 1

    stored = DaemonJobStore(daemon_module.default_daemon_db_path()).load(limit=10)[0]
    assert stored["status"] == "failed"
    assert stored["error"]
    assert stored["request"]["expected_sha256"] == digest.lower()


@pytest.mark.parametrize("digest", ["f" * 63, "g" * 64, "f" * 65])
def test_prepare_rejects_invalid_expected_sha256(digest: str) -> None:
    response = TestClient(app).post(
        "/downloads/prepare",
        headers=HEADERS,
        json={"url": "https://example.test/file.bin", "expected_sha256": digest},
    )
    assert response.status_code == 422
    assert jobs == {}


def test_restart_reconciles_running_paused_and_private_reservation(
    tmp_path: Path,
) -> None:
    store = DaemonJobStore(tmp_path / "journal.sqlite3")
    output = tmp_path / "download.bin"
    part_path_for(output).write_bytes(b"partial")
    now = time.time()
    records = [
        {
            "id": "running",
            "operation": "download",
            "url": "https://example.test/file.bin",
            "output": str(output),
            "status": "running",
            "started_at": now - 10,
            "request": {
                "url": "https://example.test/file.bin",
                "output": str(output),
            },
            "recoverable": True,
            "updated_at": now,
        },
        {
            "id": "paused",
            "operation": "download",
            "url": "https://example.test/paused.bin",
            "output": str(tmp_path / "paused.bin"),
            "status": "paused",
            "started_at": now - 20,
            "request": {"url": "https://example.test/paused.bin"},
            "recoverable": True,
            "updated_at": now,
        },
        {
            "id": "private-reservation",
            "operation": "download",
            "url": "https://example.test/file.bin?redacted",
            "output": str(tmp_path / "private.bin"),
            "status": "reserved",
            "started_at": now,
            "request": {"url": "https://example.test/file.bin?redacted"},
            "recoverable": False,
            "expires_at": now + 60,
            "updated_at": now,
        },
    ]
    for record in records:
        store.upsert(record)

    daemon_module._job_store = store
    daemon_module._restore_persisted_jobs()

    assert jobs["running"].status == "paused"
    assert "resumable download state recovered" in (jobs["running"].error or "")
    assert jobs["paused"].status == "paused"
    assert jobs["private-reservation"].status == "cancelled"
    assert jobs["private-reservation"].error


def test_lifespan_restores_and_commits_safe_reservation_across_restart() -> None:
    preflight = AsyncMock(return_value=None)

    async def transfer(_url, output: Path, *_args, **_kwargs) -> int:
        output.write_bytes(b"completed")
        return 0

    with (
        patch("slipstream.daemon._preflight_download_url", preflight),
        patch("slipstream.daemon.download", side_effect=transfer),
    ):
        with TestClient(app) as first:
            prepared = first.post(
                "/downloads/prepare",
                headers=HEADERS,
                json={"url": "https://example.test/file.bin", "output": "file.bin"},
            ).json()
            assert prepared["status"] == "reserved"

        jobs.clear()
        daemon_module._job_store = None
        with TestClient(app) as restarted:
            restored = restarted.get(f"/jobs/{prepared['id']}", headers=HEADERS)
            assert restored.status_code == 200
            assert restored.json()["status"] == "reserved"

            restarted.post(f"/downloads/{prepared['id']}/commit", headers=HEADERS)
            deadline = time.monotonic() + 2
            job = {"status": "running"}
            while job["status"] == "running" and time.monotonic() < deadline:
                time.sleep(0.01)
                job = restarted.get(f"/jobs/{prepared['id']}", headers=HEADERS).json()
            assert job["status"] == "done"

        jobs.clear()
        daemon_module._job_store = None
        with TestClient(app) as final_restart:
            recovered = final_restart.get(
                f"/jobs/{prepared['id']}", headers=HEADERS
            ).json()
            assert recovered["status"] == "done"


def test_store_prunes_old_history_and_caps_rows(tmp_path: Path) -> None:
    store = DaemonJobStore(tmp_path / "journal.sqlite3")
    now = time.time()
    for index in range(5):
        store.upsert(
            {
                "id": f"job-{index}",
                "operation": "download",
                "url": "https://example.test/file.bin",
                "output": str(tmp_path / f"file-{index}.bin"),
                "status": "done",
                "started_at": now - 100 + index,
                "finished_at": now - 100 + index,
                "return_code": 0,
                "request": {},
                "updated_at": now - 100 + index,
            }
        )
    store.upsert(
        {
            "id": "running",
            "operation": "download",
            "url": "https://example.test/active.bin",
            "output": str(tmp_path / "active.bin"),
            "status": "running",
            "started_at": now,
            "request": {},
            "updated_at": now,
        }
    )

    store.prune(max_jobs=3, max_age_seconds=10_000, now=now)
    retained = store.load(limit=20)

    assert len(retained) == 3
    assert any(record["id"] == "running" for record in retained)


def test_store_secures_database_without_chmodding_custom_parent(tmp_path: Path) -> None:
    custom_parent = tmp_path / "shared-state"
    custom_parent.mkdir(mode=0o750)
    custom_parent.chmod(0o750)

    store = DaemonJobStore(custom_parent / "daemon.sqlite3")

    assert store.path.stat().st_mode & 0o777 == 0o600
    assert custom_parent.stat().st_mode & 0o777 == 0o750


def test_peer_pairing_rejects_wrong_secret_before_public_health() -> None:
    calls: list[str] = []

    class FakeAsyncClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url: str, **_kwargs):
            calls.append(url)
            request = httpx.Request("GET", url)
            return httpx.Response(
                401, request=request, json={"detail": "invalid secret"}
            )

    with patch("slipstream.daemon.httpx.AsyncClient", FakeAsyncClient):
        response = TestClient(app).post(
            "/peers/pair",
            headers=HEADERS,
            json={
                "url": "http://192.0.2.10:8001",
                "secret": "wrong-secret",
                "name": "peer",
            },
        )

    assert response.status_code == 400
    assert calls == ["http://192.0.2.10:8001/auth-check"]


def test_peer_pairing_fetches_metadata_only_after_authenticated_check() -> None:
    calls: list[tuple[str, dict]] = []

    class FakeAsyncClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url: str, **kwargs):
            calls.append((url, kwargs.get("headers") or {}))
            request = httpx.Request("GET", url)
            payload = (
                {"authenticated": True}
                if url.endswith("/auth-check")
                else {"hostname": "verified-peer"}
            )
            return httpx.Response(200, request=request, json=payload)

    with (
        patch("slipstream.daemon.httpx.AsyncClient", FakeAsyncClient),
        patch("slipstream.daemon._save_peer", return_value={"ok": True}),
    ):
        response = TestClient(app).post(
            "/peers/pair",
            headers=HEADERS,
            json={
                "url": "http://192.0.2.10:8001",
                "secret": "correct-secret",
                "name": "",
            },
        )

    assert response.status_code == 200
    assert calls == [
        (
            "http://192.0.2.10:8001/auth-check",
            {"Authorization": "Bearer correct-secret"},
        ),
        ("http://192.0.2.10:8001/health", {}),
    ]
    assert response.json()["health"]["hostname"] == "verified-peer"


def test_daemon_app_uses_package_version() -> None:
    assert app.version == daemon_module.__version__
