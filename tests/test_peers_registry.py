"""Tests for peer config loading + registry merge."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from slipstream.peers.auth import PeerCredential, load_credentials, save_credentials
from slipstream.peers.registry import PeerRegistry, load_peers_from_env


def test_save_then_load_roundtrips(tmp_path: Path) -> None:
    path = tmp_path / "peers.json"
    save_credentials(
        [PeerCredential(url="http://a:8001", secret="s1", name="laptop")], path=path
    )
    loaded = load_credentials(path=path)
    assert loaded == [PeerCredential(url="http://a:8001", secret="s1", name="laptop")]
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_missing_file_returns_empty(tmp_path: Path) -> None:
    assert load_credentials(path=tmp_path / "nope.json") == []


def test_corrupt_file_returns_empty(tmp_path: Path) -> None:
    path = tmp_path / "peers.json"
    path.write_text("not json")
    assert load_credentials(path=path) == []


def test_credentials_reader_refuses_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target.json"
    target.write_text("[]")
    link = tmp_path / "peers.json"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable")
    assert load_credentials(path=link) == []


def test_non_list_file_returns_empty(tmp_path: Path) -> None:
    path = tmp_path / "peers.json"
    path.write_text(json.dumps({"not": "a list"}))
    assert load_credentials(path=path) == []


def test_load_peers_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SLIPSTREAM_TEST_PEERS", "http://a:8001, http://b:8001 ,")
    peers = load_peers_from_env("SLIPSTREAM_TEST_PEERS")
    assert [p.url for p in peers] == ["http://a:8001", "http://b:8001"]


def test_registry_dedupes_by_url() -> None:
    r = PeerRegistry()
    r.add(PeerCredential(url="http://a:8001/"))
    r.add(PeerCredential(url="http://a:8001", secret="s"))
    assert len(r) == 1
    assert r.peers()[0].secret == "s"


def test_registry_ignores_unsafe_urls() -> None:
    r = PeerRegistry()
    r.add_url("http://secret@a:8001")
    r.add_url("http://a:8001?token=secret")
    assert not r


def test_registry_preserves_name_and_secret_merge() -> None:
    r = PeerRegistry()
    r.add(PeerCredential(url="http://a:8001", name="laptop"))
    r.add(PeerCredential(url="http://a:8001", secret="s"))
    only = r.peers()[0]
    assert only.name == "laptop"
    assert only.secret == "s"


def test_registry_from_defaults_merges_config_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "peers.json"
    save_credentials([PeerCredential(url="http://file:8001", name="filedev")], path=path)
    monkeypatch.setenv("SLIPSTREAM_TEST_PEERS", "http://env:8001")
    r = PeerRegistry.from_defaults(config_path=path, env_var="SLIPSTREAM_TEST_PEERS")
    urls = {p.url for p in r.peers()}
    assert urls == {"http://file:8001", "http://env:8001"}


def test_registry_empty_is_falsy() -> None:
    assert not PeerRegistry()
    r = PeerRegistry()
    r.add_url("http://a:8001")
    assert r
