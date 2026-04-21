#!/usr/bin/env python3
"""Print the last local stack test summary (no screenshots needed).

Looks for:  <repo>/.slipstream-local-runs/latest/summary.json

Repo resolution:
  1) SLIPSTREAM_REPO
  2) $HOME/slipstream
  3) walk parents from cwd for scripts/ + slipstream package
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def find_repo() -> Path:
    if p := os.environ.get("SLIPSTREAM_REPO", "").strip():
        return Path(p).expanduser().resolve()
    home = Path.home() / "slipstream"
    if (home / "scripts" / "run_local_stack_test.sh").is_file():
        return home.resolve()
    here = Path.cwd().resolve()
    for d in [here, *here.parents]:
        if (d / "scripts" / "run_local_stack_test.sh").is_file():
            return d
    return home


def main() -> int:
    repo = find_repo()
    summary = repo / ".slipstream-local-runs" / "latest" / "summary.json"
    if not summary.is_file():
        print(f"No summary at {summary}\nRun:  ./scripts/run_local_stack_test.sh [auto|helpers]", file=sys.stderr)
        return 1
    data = json.loads(summary.read_text())
    print(f"repo: {repo}")
    print(f"summary: {summary}")
    print(json.dumps(data, indent=2))
    return 0 if data.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
