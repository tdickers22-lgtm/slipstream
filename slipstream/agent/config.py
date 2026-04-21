"""Persistent agent preferences (daemon URL, poll interval, planner opt-in)."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path

DEFAULT_DAEMON_URL = "http://127.0.0.1:8765"
DEFAULT_POLL_SECONDS = 2.0
DEFAULT_PATH = Path(
    os.environ.get("SLIPSTREAM_AGENT_CONFIG", "~/.slipstream/agent.json")
).expanduser()


@dataclass
class AgentConfig:
    """Runtime config for the menubar agent."""

    daemon_url: str = DEFAULT_DAEMON_URL
    poll_interval_s: float = DEFAULT_POLL_SECONDS
    use_planner: bool = True
    default_mode: str = "auto"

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
            daemon_url=str(data.get("daemon_url", DEFAULT_DAEMON_URL)),
            poll_interval_s=float(data.get("poll_interval_s", DEFAULT_POLL_SECONDS)),
            use_planner=bool(data.get("use_planner", True)),
            default_mode=str(data.get("default_mode", "auto")),
        )

    def save(self, path: Path | None = None) -> None:
        target = Path(path) if path else DEFAULT_PATH
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2, sort_keys=True))
        tmp.replace(target)
