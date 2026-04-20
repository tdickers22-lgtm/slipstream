#!/usr/bin/env bash
# Benchmark slipstream against curl (single connection) and aria2c (parallel from user IP).
# Usage: bench/bench.sh [URL]
#
# Pick a URL from a server with no CDN edge near you for the most honest test.
# The Ubuntu mirror in this default is CDN-fronted, so the delta may be muted.

set -euo pipefail

URL="${1:-https://releases.ubuntu.com/24.04/ubuntu-24.04.1-live-server-amd64.iso}"
OUT="${OUT:-bench/out}"
mkdir -p "$OUT"

run() {
    local label="$1"
    shift
    echo
    echo "=== $label ==="
    # /usr/bin/time gives real/user/sys; on macOS, install gnu-time via brew or drop the -v.
    if command -v gtime &>/dev/null; then
        gtime -f "elapsed=%es rss=%MKB" "$@"
    else
        time "$@"
    fi
}

run "curl (single connection)" curl -sLo "$OUT/curl.bin" "$URL"

if command -v aria2c &>/dev/null; then
    rm -f "$OUT/aria.bin"
    run "aria2c (16 parallel, user IP)" aria2c -x 16 -s 16 --console-log-level=warn \
        -d "$OUT" -o "aria.bin" "$URL"
fi

run "slipstream" slipstream "$URL" -o "$OUT/slipstream.bin"

echo
echo "output sizes:"
ls -la "$OUT"
