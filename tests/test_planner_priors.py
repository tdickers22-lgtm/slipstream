"""Tests for the persistent lane priors store."""

from __future__ import annotations

import json
from pathlib import Path

from slipstream.planner.priors import PriorsStore


def test_update_then_get_roundtrips(tmp_path: Path) -> None:
    store = PriorsStore(path=tmp_path / "priors.json")
    store.update("https://origin.example.com/file", "helper:h1", mbps=100.0, rtt_ms=50.0)
    store.save()

    fresh = PriorsStore(path=tmp_path / "priors.json")
    prior = fresh.get("https://origin.example.com/file", "helper:h1")
    assert prior is not None
    assert prior.mbps == 100.0
    assert prior.rtt_ms == 50.0
    assert prior.trials == 1


def test_ema_smooths_subsequent_updates(tmp_path: Path) -> None:
    store = PriorsStore(path=tmp_path / "priors.json", alpha=0.5)
    store.update("https://x.example/f", "helper:h1", mbps=100.0, rtt_ms=100.0)
    store.update("https://x.example/f", "helper:h1", mbps=200.0, rtt_ms=50.0)
    prior = store.get("https://x.example/f", "helper:h1")
    assert prior is not None
    assert prior.trials == 2
    assert 100.0 < prior.mbps < 200.0
    assert 50.0 < prior.rtt_ms < 100.0


def test_missing_file_returns_empty(tmp_path: Path) -> None:
    store = PriorsStore(path=tmp_path / "does-not-exist.json")
    assert store.get("https://x/y", "direct") is None


def test_corrupt_file_is_ignored(tmp_path: Path) -> None:
    path = tmp_path / "priors.json"
    path.write_text("not json")
    store = PriorsStore(path=path)
    assert store.get("https://x/y", "direct") is None


def test_different_destinations_do_not_collide(tmp_path: Path) -> None:
    store = PriorsStore(path=tmp_path / "priors.json")
    store.update("https://a.example/x", "helper:h1", mbps=10.0, rtt_ms=10.0)
    store.update("https://b.example/x", "helper:h1", mbps=500.0, rtt_ms=500.0)
    assert store.get("https://a.example/x", "helper:h1").mbps == 10.0
    assert store.get("https://b.example/x", "helper:h1").mbps == 500.0


def test_www_alias_reuses_bare_host_prior(tmp_path: Path) -> None:
    store = PriorsStore(path=tmp_path / "priors.json")
    store.update("https://releases.ubuntu.com/24.04/file.iso", "direct", 100.0, 225.0)

    prior = store.get("https://www.releases.ubuntu.com/24.04/file.iso", "direct")

    assert prior is not None
    assert prior.mbps == 100.0


def test_legacy_www_key_still_reads(tmp_path: Path) -> None:
    path = tmp_path / "priors.json"
    path.write_text(
        json.dumps(
            {
                "www.example.com::helper:https://h1.example": {
                    "mbps": 40.0,
                    "rtt_ms": 80.0,
                    "trials": 2,
                    "last_seen_epoch": 1.0,
                }
            }
        )
    )
    store = PriorsStore(path=path)

    prior = store.get("https://www.example.com/file.bin", "helper:https://h1.example")

    assert prior is not None
    assert prior.mbps == 40.0
    assert prior.trials == 2


def test_save_writes_json(tmp_path: Path) -> None:
    path = tmp_path / "priors.json"
    store = PriorsStore(path=path)
    store.update("https://x.example/f", "direct", mbps=1.0, rtt_ms=2.0)
    store.save()
    data = json.loads(path.read_text())
    assert any(key.endswith("direct") for key in data)
