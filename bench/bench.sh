#!/usr/bin/env bash
# Thin wrapper around bench/benchmark.py for one-line runs.
# For multi-URL sweeps and full options, invoke benchmark.py directly.
#
# Usage: bench/bench.sh [URL]

set -euo pipefail

URL="${1:-https://ftp.riken.jp/Linux/kernel.org/linux/kernel/v6.x/linux-6.1.tar.xz}"
OUT="${OUT:-bench/out/$(date -u +%Y%m%d-%H%M%S)}"

methods="curl,slipstream"
if command -v aria2c &>/dev/null; then
    methods="curl,aria2c,slipstream"
fi

python "$(dirname "$0")/benchmark.py" \
    "$URL" \
    --methods "$methods" \
    --trials "${TRIALS:-3}" \
    --out "$OUT"

echo
echo "report: $OUT.md"
