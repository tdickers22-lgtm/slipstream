#!/bin/bash
# Run phase2_real.sh across progressively larger files.
#
# Usage:
#   ./bench/phase2_size_ladder.sh
#   SLIPSTREAM_LADDER_URLS="https://...100MB.bin https://...1GB.bin" ./bench/phase2_size_ladder.sh
set -euo pipefail

REPO=$(cd "$(dirname "$0")/.." && pwd)
RUNS_DIR="$REPO/bench/runs"
LADDER_LOG="$RUNS_DIR/ladder-$(date +%Y%m%d-%H%M%S).log"

mkdir -p "$RUNS_DIR"

DEFAULT_URLS=(
  "https://ash-speed.hetzner.com/100MB.bin"
  "https://ash-speed.hetzner.com/1GB.bin"
  "https://releases.ubuntu.com/24.04.1/ubuntu-24.04.1-live-server-amd64.iso"
)

if [ -n "${SLIPSTREAM_LADDER_URLS:-}" ]; then
  # shellcheck disable=SC2206
  URLS=(${SLIPSTREAM_LADDER_URLS})
else
  URLS=("${DEFAULT_URLS[@]}")
fi

echo "[ladder] writing log: $LADDER_LOG" | tee -a "$LADDER_LOG"
echo "[ladder] urls: ${#URLS[@]}" | tee -a "$LADDER_LOG"

for url in "${URLS[@]}"; do
  echo | tee -a "$LADDER_LOG"
  echo "=== ladder run: $url ===" | tee -a "$LADDER_LOG"

  before_latest=$(readlink "$RUNS_DIR/latest" 2>/dev/null || true)

  SLIPSTREAM_TRIAL_URL="$url" "$REPO/bench/phase2_real.sh" | tee -a "$LADDER_LOG"

  after_latest=$(readlink "$RUNS_DIR/latest" 2>/dev/null || true)
  if [ -n "$after_latest" ] && [ "$after_latest" != "$before_latest" ]; then
    summary="$RUNS_DIR/$after_latest/summary.json"
    if [ -f "$summary" ]; then
      echo "[ladder] summary: $summary" | tee -a "$LADDER_LOG"
      python3 - "$summary" <<'PY' | tee -a "$LADDER_LOG"
import json, sys
path = sys.argv[1]
data = json.load(open(path))
print(f"url: {data.get('url')}")
for row in data.get("trials", []):
    trial = row.get("trial", "?")
    time = row.get("time", "?")
    integrity = row.get("integrity", "n/a")
    print(f"  {trial:22s} {time:>8s} integrity={integrity}")
PY
    fi
  fi
done

echo
echo "[ladder] done. full log: $LADDER_LOG"
