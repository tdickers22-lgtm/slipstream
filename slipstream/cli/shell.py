"""Install OS shell helpers so downloads can start from Finder / Explorer."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from ..daemon_auth import normalize_daemon_url
from ..utils import atomic_write_text


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="slipstream shell",
        description="Install Slipstream shell integration (context menus, URL handler scripts).",
    )
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("install", help="write helper scripts and print OS-specific setup steps")
    sub.add_parser("paths", help="print paths where install scripts were written")
    return p


def _support_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Slipstream"
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "Slipstream"
    return Path.home() / ".local" / "share" / "slipstream"


def _daemon_url() -> str:
    raw = os.environ.get("SLIPSTREAM_DAEMON_URL", "http://127.0.0.1:8765")
    return normalize_daemon_url(raw)


def write_install_scripts() -> Path:
    """Create ``slipstream-url-handler`` script; return its directory."""
    base = _support_dir()
    base.mkdir(parents=True, exist_ok=True)
    url = _daemon_url()
    if sys.platform == "win32":
        ps1 = base / "slipstream-url-handler.ps1"
        atomic_write_text(
            ps1,
            f"""$u = $args[0]
if (-not $u) {{ $u = Get-Clipboard }}
$token = $env:SLIPSTREAM_DAEMON_TOKEN
if (-not $token) {{
  $tokenPath = $env:SLIPSTREAM_DAEMON_TOKEN_FILE
  if (-not $tokenPath) {{ $tokenPath = Join-Path $HOME '.slipstream/daemon.token' }}
  $token = (Get-Content -Raw $tokenPath).Trim()
}}
Invoke-RestMethod -Uri '{url}/downloads' -Method Post -ContentType 'application/json' `
  -Headers @{{ Authorization = "Bearer $token" }} `
  -Body (@{{ url = $u; mode = 'auto'; planner = $true }} | ConvertTo-Json)
""",
            mode=0o600,
        )
        return base
    sh = base / "slipstream-url-handler.sh"
    atomic_write_text(
        sh,
        f"""#!/bin/sh
# Queues a download via the local Slipstream daemon (default {url}).
set -eu
URL="${{1:-}}"
if [ -z "$URL" ]; then
  if command -v pbpaste >/dev/null 2>&1; then
    URL="$(pbpaste)"
  elif command -v wl-paste >/dev/null 2>&1; then
    URL="$(wl-paste --no-newline)"
  elif command -v xclip >/dev/null 2>&1; then
    URL="$(xclip -o -selection clipboard)"
  else
    echo 'error: pass a URL or install a supported clipboard command' >&2
    exit 2
  fi
fi
[ -n "$URL" ] || {{ echo 'error: URL is empty' >&2; exit 2; }}
TOKEN="${{SLIPSTREAM_DAEMON_TOKEN:-}}"
if [ -z "$TOKEN" ]; then
  TOKEN="$(cat "${{SLIPSTREAM_DAEMON_TOKEN_FILE:-$HOME/.slipstream/daemon.token}}")"
fi
BODY="$(python3 -c 'import json, sys; print(json.dumps({{"url": sys.argv[1], "mode": "auto", "planner": True}}))' "$URL")"
exec curl -fsS -X POST '{url}/downloads' -H 'Content-Type: application/json' \\
  -H "Authorization: Bearer $TOKEN" \\
  --data-binary "$BODY"
""",
        mode=0o755,
    )
    return base


def print_install_instructions(base: Path) -> None:
    """Print how to attach the helper to Finder / Explorer."""
    if sys.platform == "darwin":
        script = base / "slipstream-url-handler.sh"
        print(
            "macOS (Finder)\n"
            "--------------\n"
            "1) Open Automator → New → Quick Action.\n"
            "2) Workflow receives: 'URLs' in 'Finder'.\n"
            f"3) Add 'Run Shell Script' (pass input as arguments) and paste:\n"
            f"     {script} \"$@\"\n"
            "4) Save as 'Download with Slipstream'.\n"
            "5) In Finder, right‑click a downloaded .webloc or use Services.\n"
            "\n"
            "Tip: for plain text URLs, copy the link and run the script from Terminal:\n"
            f"  {script} 'https://example.com/file.zip'\n"
        )
    elif sys.platform == "win32":
        ps1 = base / "slipstream-url-handler.ps1"
        print(
            "Windows (Explorer)\n"
            "------------------\n"
            "Run PowerShell as your user (no admin required for a per-user menu in many setups):\n"
            f"  powershell -ExecutionPolicy Bypass -File \"{ps1}\" \"https://…\"\n"
            "\n"
            "To add a static context menu entry, use the Registry under\n"
            "  HKEY_CURRENT_USER\\Software\\Classes\\*\\shell\\\n"
            "or a tool like 'Context Menu Editor' pointing at the script above.\n"
        )
    else:
        script = base / "slipstream-url-handler.sh"
        print(
            "Linux\n"
            "-----\n"
            f"Use {script} from a desktop launcher or bind a custom shortcut.\n"
            "Example: bind a hotkey to `slipstream $(xclip -o)`.\n"
        )


def shell_cli_main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    base = write_install_scripts()
    if args.command == "paths":
        print(base)
        return
    print_install_instructions(base)
    print(f"Helper files written under: {base}")
