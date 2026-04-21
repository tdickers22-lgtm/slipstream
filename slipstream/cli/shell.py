"""Install OS shell helpers so downloads can start from Finder / Explorer."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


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
    return os.environ.get("SLIPSTREAM_DAEMON_URL", "http://127.0.0.1:8765").rstrip("/")


def write_install_scripts() -> Path:
    """Create ``slipstream-url-handler`` script; return its directory."""
    base = _support_dir()
    base.mkdir(parents=True, exist_ok=True)
    url = _daemon_url()
    if sys.platform == "win32":
        ps1 = base / "slipstream-url-handler.ps1"
        ps1.write_text(
            f"""$u = $args[0]
if (-not $u) {{ $u = Get-Clipboard }}
Invoke-RestMethod -Uri '{url}/downloads' -Method Post -ContentType 'application/json' `
  -Body (@{{ url = $u; mode = 'auto'; planner = $true }} | ConvertTo-Json)
""",
            encoding="utf-8",
        )
        return base
    sh = base / "slipstream-url-handler.sh"
    sh.write_text(
        f"""#!/bin/sh
# Queues a download via the local Slipstream daemon (default {url}).
URL="${{1:-$(pbpaste 2>/dev/null)}}"
exec curl -fsS -X POST '{url}/downloads' -H 'Content-Type: application/json' \\
  -d "{{\\"url\\":\\"$URL\\",\\"mode\\":\\"auto\\",\\"planner\\":true}}"
""",
        encoding="utf-8",
    )
    sh.chmod(0o755)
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
