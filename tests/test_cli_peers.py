"""Tests for peer-management CLI helpers."""

from __future__ import annotations

from pathlib import Path

import pytest

import slipstream.peers.auth as auth
from slipstream.cli.peers import _remove_peer, _save_peer, _validate_peer_url
from slipstream.peers.auth import PeerCredential, load_credentials


@pytest.fixture
def peer_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "peers.json"
    monkeypatch.setattr(auth, "DEFAULT_PATH", path)
    return path


def test_cli_save_and_remove_peer(peer_file: Path) -> None:
    _save_peer(PeerCredential(url="http://192.168.1.20:8001", name="laptop"))
    assert load_credentials() == [
        PeerCredential(url="http://192.168.1.20:8001", name="laptop")
    ]

    assert _remove_peer("http://192.168.1.20:8001")
    assert load_credentials() == []


def test_cli_validate_peer_url_rejects_relative() -> None:
    with pytest.raises(ValueError):
        _validate_peer_url("not-a-url")


@pytest.mark.parametrize(
    "url",
    [
        "http://user:secret@192.168.1.20:8001",
        "http://192.168.1.20:8001?token=secret",
        "http://192.168.1.20:8001/#fragment",
        "http://192.168.1.20:8001/path with space",
    ],
)
def test_cli_validate_peer_url_rejects_unsafe_components(url: str) -> None:
    with pytest.raises(ValueError):
        _validate_peer_url(url)
