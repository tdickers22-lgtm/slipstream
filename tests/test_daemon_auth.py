from __future__ import annotations

import os
import stat

import pytest
from fastapi.testclient import TestClient

from slipstream.daemon import app
from slipstream.daemon_auth import (
    configured_daemon_token,
    load_or_create_daemon_token,
)


def test_daemon_token_is_generated_with_private_permissions(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "private" / "daemon.token"
    monkeypatch.delenv("SLIPSTREAM_DAEMON_TOKEN", raising=False)
    monkeypatch.setenv("SLIPSTREAM_DAEMON_TOKEN_FILE", str(path))

    token = load_or_create_daemon_token()

    assert len(token) >= 32
    assert configured_daemon_token() == token
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_daemon_reuses_existing_token_and_repairs_permissions(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "daemon.token"
    token = "existing-daemon-token-that-is-longer-than-32-bytes"
    path.write_text(token)
    path.chmod(0o644)
    monkeypatch.delenv("SLIPSTREAM_DAEMON_TOKEN", raising=False)
    monkeypatch.setenv("SLIPSTREAM_DAEMON_TOKEN_FILE", str(path))

    assert load_or_create_daemon_token() == token
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_daemon_rejects_short_environment_token(monkeypatch) -> None:
    monkeypatch.setenv("SLIPSTREAM_DAEMON_TOKEN", "too-short")

    with pytest.raises(RuntimeError, match="at least 32"):
        load_or_create_daemon_token()


def test_daemon_token_refuses_symlinks(tmp_path, monkeypatch) -> None:
    victim = tmp_path / "victim"
    victim.write_text("v" * 40)
    path = tmp_path / "private" / "daemon.token"
    path.parent.mkdir()
    try:
        path.symlink_to(victim)
    except OSError:
        pytest.skip("symlinks are unavailable")
    monkeypatch.delenv("SLIPSTREAM_DAEMON_TOKEN", raising=False)
    monkeypatch.setenv("SLIPSTREAM_DAEMON_TOKEN_FILE", str(path))

    with pytest.raises(RuntimeError, match="cannot read daemon token file"):
        load_or_create_daemon_token()
    assert victim.read_text() == "v" * 40


def test_asgi_lifespan_creates_token_before_first_request(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "daemon.token"
    monkeypatch.delenv("SLIPSTREAM_DAEMON_TOKEN", raising=False)
    monkeypatch.setenv("SLIPSTREAM_DAEMON_TOKEN_FILE", str(path))

    with TestClient(app):
        assert path.exists()
        assert configured_daemon_token()
