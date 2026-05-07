"""macOS menubar app for Slipstream.

Design:
* The daemon is the source of truth. The agent only polls it. If the
  daemon is offline, the agent shows "(off)" and prompts-but-doesn't
  crash.
* Menu is split into static actions (top) and a dynamic submenu of
  recent transfers (bottom). The submenu is cleared and rebuilt on
  each poll cycle; individual MenuItem clicks route to ``_on_click_job``.
* Finished transfers reveal in Finder on click. Active transfers show
  status only (pause/resume is deferred work).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

try:
    import rumps
except ImportError:  # pragma: no cover - import-time guard only
    rumps = None  # type: ignore[assignment]

from .config import AgentConfig
from .daemon_client import DaemonClient, DaemonUnreachable


RECENT_TRANSFERS_LIMIT = 10


def _format_job(job: dict[str, Any]) -> str:
    """One-line label for a transfer, used as the MenuItem title."""
    status = job.get("status", "?")
    output = job.get("output") or job.get("url") or "?"
    name = Path(output).name or output
    if status == "running":
        return f"↓ {name}"
    if status == "done":
        return f"✓ {name}"
    if status == "failed":
        return f"✗ {name}"
    if status == "cancelled":
        return f"– {name}"
    if status == "paused":
        return f"Ⅱ {name}"
    if status == "cancelling":
        return f"… {name}"
    if status == "pausing":
        return f"… {name}"
    return f"? {name} ({status})"


def _read_clipboard() -> str:
    """Read clipboard content as a URL candidate. Empty on any failure."""
    try:
        r = subprocess.run(
            ["pbpaste"], capture_output=True, text=True, check=True, timeout=5
        )
        return r.stdout.strip()
    except (subprocess.SubprocessError, FileNotFoundError):
        return ""


def _reveal_in_finder(path: str) -> None:
    if Path(path).exists():
        subprocess.Popen(["open", "-R", path])


if rumps is not None:  # Only define the rumps.App subclass when importable.

    class SlipstreamAgentApp(rumps.App):  # type: ignore[misc,no-any-unimported]
        """Menubar app.

        Subclasses :class:`rumps.App`. The poll cycle is driven by the
        ``@rumps.timer`` decorator on :meth:`_refresh`.
        """

        def __init__(self) -> None:
            super().__init__(name="Slipstream", title="🚀", quit_button="Quit")
            self.config = AgentConfig.load()
            self.client = DaemonClient(self.config.daemon_url)
            self._transfers_menu = rumps.MenuItem("Recent transfers")
            self.menu = [
                rumps.MenuItem("New download...", callback=self.on_new_download),
                rumps.MenuItem("Paste URL from clipboard", callback=self.on_paste_url),
                rumps.MenuItem("Discover Wi‑Fi helpers…", callback=self.on_discover_helpers),
                None,
                self._transfers_menu,
                None,
                rumps.MenuItem("Open priors file", callback=self.on_open_priors),
                rumps.MenuItem("Open dashboard", callback=self.on_open_dashboard),
                rumps.MenuItem("Daemon API docs", callback=self.on_open_daemon),
                rumps.MenuItem("Toggle planner", callback=self.on_toggle_planner),
            ]
            # Don't refresh in __init__; the submenu isn't fully attached to
            # the NSStatusItem yet on some rumps versions. The first timer
            # tick (1-2 seconds after launch) handles the initial poll.

        # ---- periodic poll ------------------------------------------------

        @rumps.timer(2.0)
        def _tick(self, _sender: Any) -> None:  # noqa: D401
            self._refresh()

        def _refresh(self) -> None:
            try:
                jobs = self.client.list_downloads()
            except DaemonUnreachable:
                self.title = "🚀 (off)"
                self._rebuild_transfers([], placeholder="daemon not reachable")
                return
            except Exception as e:  # noqa: BLE001 - never let the timer tick kill the app
                self.title = "🚀 (err)"
                self._rebuild_transfers([], placeholder=f"error: {e}")
                return

            active = [j for j in jobs if j.get("status") == "running"]
            self.title = f"🚀 {len(active)}" if active else "🚀"
            self._rebuild_transfers(
                jobs[-RECENT_TRANSFERS_LIMIT:], placeholder="no transfers yet"
            )

        def _rebuild_transfers(
            self, jobs: list[dict[str, Any]], placeholder: str = ""
        ) -> None:
            """Replace the submenu children with one MenuItem per job.

            Uses an iterate+``del`` loop rather than ``.clear()`` because
            rumps' MenuItem doesn't reliably expose ``clear()`` across
            versions, and we never want a menu-op exception to take down
            the app.
            """
            try:
                existing = list(self._transfers_menu.keys())
            except AttributeError:
                existing = []
            for key in existing:
                try:
                    del self._transfers_menu[key]
                except (KeyError, AttributeError):
                    pass

            if not jobs:
                if placeholder:
                    try:
                        self._transfers_menu.add(rumps.MenuItem(placeholder))
                    except Exception:  # noqa: BLE001
                        pass
                return

            for job in jobs:
                label = _format_job(job)

                def _cb(_sender: Any, j: dict[str, Any] = job) -> None:
                    self._on_click_job(j)

                try:
                    self._transfers_menu.add(rumps.MenuItem(label, callback=_cb))
                except Exception:  # noqa: BLE001
                    # Duplicate label (same filename shown twice) silently
                    # overwrites in rumps; any other failure we swallow too
                    # so the menu never takes the app down.
                    continue

        # ---- menu actions -------------------------------------------------

        def on_new_download(self, _sender: Any) -> None:
            resp = rumps.Window(
                title="New download",
                message="Paste an HTTP(S) URL:",
                default_text="",
                ok="Download",
                cancel="Cancel",
                dimensions=(480, 20),
            ).run()
            if not resp.clicked:
                return
            url = resp.text.strip()
            if not url.startswith(("http://", "https://")):
                rumps.alert("Not a URL", "Slipstream only handles http:// and https://.")
                return
            self._queue_download(url)

        def on_paste_url(self, _sender: Any) -> None:
            url = _read_clipboard()
            if not url.startswith(("http://", "https://")):
                rumps.alert("Clipboard does not contain a URL")
                return
            self._queue_download(url)

        def on_open_priors(self, _sender: Any) -> None:
            path = Path("~/.slipstream/priors.json").expanduser()
            if path.exists():
                subprocess.Popen(["open", str(path)])
            else:
                rumps.alert(
                    "No priors yet",
                    f"{path} will be created on the first planner-enabled transfer.",
                )

        def on_open_daemon(self, _sender: Any) -> None:
            subprocess.Popen(["open", f"{self.config.daemon_url}/docs"])

        def on_open_dashboard(self, _sender: Any) -> None:
            subprocess.Popen(["open", f"{self.config.daemon_url}/ui"])

        def on_discover_helpers(self, _sender: Any) -> None:
            try:
                raw = self.client.discover_peers(timeout_s=2.0)
            except DaemonUnreachable as e:
                rumps.alert("Daemon not reachable", f"Is slipstream-daemon running?\n\n{e}")
                return
            if not raw:
                rumps.alert(
                    "No helpers found",
                    "No Slipstream peers on this LAN. On another device run the helper with "
                    "SLIPSTREAM_PEER_ADVERTISE=1 (and install zeroconf for mDNS).",
                )
                return
            lines = []
            for p in raw[:16]:
                u = p.get("url", "")
                n = p.get("name") or ""
                src = p.get("source") or ""
                lines.append(f"{u}\n  {n or '(unnamed)'}  [{src}]")
            rumps.alert("LAN helpers", "\n\n".join(lines))

        def on_toggle_planner(self, _sender: Any) -> None:
            self.config.use_planner = not self.config.use_planner
            self.config.save()
            state = "ON" if self.config.use_planner else "OFF"
            rumps.notification(
                "Slipstream",
                f"Planner {state}",
                f"Future downloads will use {'v2 planner' if self.config.use_planner else 'legacy v1 path'}.",
            )

        # ---- helpers ------------------------------------------------------

        def _queue_download(self, url: str) -> None:
            try:
                self.client.create_download(
                    url,
                    mode=self.config.default_mode,
                    planner=self.config.use_planner,
                    product_model=self.config.default_product_model,
                )
                rumps.notification("Slipstream", "Download queued", url[:80])
            except DaemonUnreachable as e:
                rumps.alert("Daemon not reachable", f"Is slipstream-daemon running?\n\n{e}")

        def _on_click_job(self, job: dict[str, Any]) -> None:
            if job.get("status") == "running":
                try:
                    self.client.pause_download(job.get("id", ""))
                    rumps.notification("Slipstream", "Transfer paused", job.get("url", "")[:80])
                except DaemonUnreachable as e:
                    rumps.alert("Daemon not reachable", str(e))
                return
            if job.get("status") == "paused":
                try:
                    self.client.resume_download(job.get("id", ""))
                    rumps.notification("Slipstream", "Transfer resumed", job.get("url", "")[:80])
                except DaemonUnreachable as e:
                    rumps.alert("Daemon not reachable", str(e))
                return
            if job.get("status") == "done":
                _reveal_in_finder(job.get("output", ""))


def main() -> None:
    if rumps is None:
        sys.stderr.write(
            "slipstream-agent requires the 'rumps' package (macOS only).\n"
            "Install with: pip install 'slipstream[agent]'\n"
        )
        raise SystemExit(1)
    SlipstreamAgentApp().run()


if __name__ == "__main__":
    main()
