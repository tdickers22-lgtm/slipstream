"""Slipstream desktop agent: macOS menubar frontend for slipstream-daemon.

Install the optional dependency to use it:

    pip install 'slipstream[agent]'

Run:

    slipstream-agent

It polls the local daemon on http://127.0.0.1:8765 every couple seconds,
shows transfer state in the menubar, and lets you queue new downloads via
a small dialog or clipboard paste. The daemon must be running
(``slipstream-daemon &``); if it is not reachable, the menubar title
shows ``(off)`` and the transfer submenu reflects that.
"""

from .config import AgentConfig
from .daemon_client import DaemonClient, DaemonUnreachable

__all__ = ["AgentConfig", "DaemonClient", "DaemonUnreachable"]
