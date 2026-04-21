"""Agent config persistence and graceful defaults."""

from __future__ import annotations

import json
from pathlib import Path

from slipstream.agent.config import DEFAULT_DAEMON_URL, AgentConfig


def test_defaults_when_file_missing(tmp_path: Path) -> None:
    cfg = AgentConfig.load(path=tmp_path / "nope.json")
    assert cfg.daemon_url == DEFAULT_DAEMON_URL
    assert cfg.use_planner is True
    assert cfg.default_mode == "auto"


def test_corrupt_file_falls_back_to_defaults(tmp_path: Path) -> None:
    path = tmp_path / "agent.json"
    path.write_text("not json")
    cfg = AgentConfig.load(path=path)
    assert cfg.daemon_url == DEFAULT_DAEMON_URL


def test_non_dict_file_falls_back_to_defaults(tmp_path: Path) -> None:
    path = tmp_path / "agent.json"
    path.write_text(json.dumps(["not", "a", "dict"]))
    cfg = AgentConfig.load(path=path)
    assert cfg.daemon_url == DEFAULT_DAEMON_URL


def test_save_then_load_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "agent.json"
    cfg = AgentConfig(
        daemon_url="http://192.168.1.2:8765",
        poll_interval_s=5.0,
        use_planner=False,
        default_mode="direct",
    )
    cfg.save(path=path)

    reloaded = AgentConfig.load(path=path)
    assert reloaded == cfg


def test_partial_file_fills_in_defaults(tmp_path: Path) -> None:
    path = tmp_path / "agent.json"
    path.write_text(json.dumps({"daemon_url": "http://localhost:9999"}))
    cfg = AgentConfig.load(path=path)
    assert cfg.daemon_url == "http://localhost:9999"
    assert cfg.poll_interval_s == 2.0
    assert cfg.use_planner is True
