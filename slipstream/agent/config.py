"""Persistent agent preferences (daemon URL, poll interval, planner opt-in)."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path

from ..daemon_auth import normalize_daemon_url
from ..utils import atomic_write_json

DEFAULT_DAEMON_URL = "http://127.0.0.1:8765"
DEFAULT_POLL_SECONDS = 2.0
DEFAULT_PRODUCT_MODEL = "balanced"
DEFAULT_PATH = Path(
    os.environ.get("SLIPSTREAM_AGENT_CONFIG", "~/.slipstream/agent.json")
).expanduser()
_MODES = {"auto", "direct", "hybrid", "helpers"}
_PRODUCT_MODELS = {"turbo", "balanced", "latency", "relay", "hybrid", "direct"}


@dataclass
class AgentConfig:
    """Runtime config for the menubar agent."""

    daemon_url: str = DEFAULT_DAEMON_URL
    poll_interval_s: float = DEFAULT_POLL_SECONDS
    use_planner: bool = True
    default_mode: str = "auto"
    default_product_model: str = DEFAULT_PRODUCT_MODEL

    @classmethod
    def load(cls, path: Path | None = None) -> "AgentConfig":
        """Read ``path`` (defaults to ``~/.slipstream/agent.json``).

        Failures (missing file, invalid JSON, permission errors) silently
        fall back to defaults - the agent must never block on config I/O.
        """
        target = Path(path) if path else DEFAULT_PATH
        if not target.exists():
            return cls()
        try:
            data = json.loads(target.read_text())
        except (json.JSONDecodeError, OSError):
            return cls()
        if not isinstance(data, dict):
            return cls()
        return cls(
            daemon_url=_daemon_url_value(data.get("daemon_url", DEFAULT_DAEMON_URL)),
            poll_interval_s=_positive_float(
                data.get("poll_interval_s", DEFAULT_POLL_SECONDS),
                DEFAULT_POLL_SECONDS,
            ),
            use_planner=_bool_value(data.get("use_planner", True), True),
            default_mode=_mode_value(data.get("default_mode", "auto")),
            default_product_model=_product_model_value(
                data.get("default_product_model", DEFAULT_PRODUCT_MODEL)
            ),
        )

    def save(self, path: Path | None = None) -> None:
        target = Path(path) if path else DEFAULT_PATH
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = asdict(self)
        payload["daemon_url"] = _daemon_url_value(self.daemon_url)
        atomic_write_json(target, payload)


def _positive_float(value: object, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _daemon_url_value(value: object) -> str:
    try:
        return normalize_daemon_url(str(value))
    except ValueError:
        return DEFAULT_DAEMON_URL


def _bool_value(value: object, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return default


def _mode_value(value: object) -> str:
    mode = str(value)
    return mode if mode in _MODES else "auto"


def _product_model_value(value: object) -> str:
    model = str(value).strip().lower()
    return model if model in _PRODUCT_MODELS else DEFAULT_PRODUCT_MODEL
