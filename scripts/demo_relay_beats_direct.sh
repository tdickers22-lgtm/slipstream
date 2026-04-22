#!/usr/bin/env bash
# Demo where --mode auto genuinely prefers the helper relay over direct.
#
# local_origin_range.py + ORIGIN_SLOW_PATH_BPS throttles *client* Range GETs to
# the origin. slipstream-helper adds X-Slipstream-Helper: 1 on upstream GETs,
# which this harness treats as an unthrottled fetch — modeling "helper is on a
# fast path to the origin" without lying about probe math.
#
# Requires: pip install -e .  (slipstream, slipstream-helper, slipstream-coordinator on PATH)
#
#   ./scripts/demo_relay_beats_direct.sh
#
# Artifacts under .slipstream-local-runs/demo-asym-<timestamp>/
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO" || exit 1

command -v slipstream >/dev/null || {
  echo "slipstream not on PATH (try: pip install -e .)"
  exit 1
}
test -f "$REPO/scripts/local_origin_range.py" || {
  echo "missing $REPO/scripts/local_origin_range.py"
  exit 1
}

RUN_ROOT="$REPO/.slipstream-local-runs"
RUN="$RUN_ROOT/demo-asym-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$RUN"

wait_for_http() {
  local label="$1"
  local url="$2"
  shift 2
  for ((i = 1; i <= 120; i++)); do
    if curl -sf "$@" "$url" >/dev/null; then
      return 0
    fi
    sleep 0.1
  done
  echo "timed out waiting for $label at $url" >&2
  return 1
}

dd if=/dev/zero of="$RUN/source.bin" bs=1048576 count=120 2>/dev/null

export ORIGIN_FILE="$RUN/source.bin" ORIGIN_PORT=19998
# ~500 Kbps cap on the client→origin path (direct lane probes + direct chunks).
export ORIGIN_SLOW_PATH_BPS=500000

python3 "$REPO/scripts/local_origin_range.py" >"$RUN/origin.log" 2>&1 &
PID_O=$!

echo '["http://127.0.0.1:18081"]' >"$RUN/helpers.json"
export SLIPSTREAM_TELEMETRY_FILE="$RUN/events.jsonl"
export SLIPSTREAM_BILLING_LOG="$RUN/billing.jsonl"
export SLIPSTREAM_TENANT_ID="demo-asymmetric-origin"

SLIPSTREAM_ALLOW_PRIVATE_TARGETS=1 \
  SLIPSTREAM_HELPER_SEND_UPSTREAM_HINT=1 \
  PORT=18081 \
  slipstream-helper >"$RUN/helper.log" 2>&1 &
PID_H=$!
SLIPSTREAM_HELPERS="$RUN/helpers.json" PORT=18080 slipstream-coordinator >"$RUN/coordinator.log" 2>&1 &
PID_C=$!

cleanup() {
  kill "$PID_O" "$PID_H" "$PID_C" 2>/dev/null || true
}
trap cleanup EXIT

wait_for_http "origin" "http://127.0.0.1:19998/f.bin" -I
wait_for_http "helper" "http://127.0.0.1:18081/health"
wait_for_http "coordinator" "http://127.0.0.1:18080/health"

URL="http://127.0.0.1:19998/f.bin"
set +e
SLIPSTREAM_COORDINATOR="http://127.0.0.1:18080" \
  slipstream "$URL" -o "$RUN/download.bin" -f --mode auto --chunk-size 8m 2>&1 | tee "$RUN/slipstream.log"
RC=${PIPESTATUS[0]}
set -e

ln -sfn "$RUN" "$RUN_ROOT/latest-demo-asym"
export SCRIPT_RC="$RC"
export RUN_DIR="$RUN"

python3 <<PY
import hashlib, json, os, pathlib, re

run = pathlib.Path(os.environ["RUN_DIR"])
log = (run / "slipstream.log").read_text(errors="replace") if (run / "slipstream.log").exists() else ""
src = run / "source.bin"
dst = run / "download.bin"
rc = int(os.environ["SCRIPT_RC"])

def sha256(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

ok = dst.exists() and src.exists() and dst.stat().st_size == src.stat().st_size
sha_ok = False
if ok:
    sha_ok = sha256(src) == sha256(dst)

helper_lane = bool(re.search(r"lane\s+[^\n]*18081", log))
direct_only = bool(re.search(r"plan:\s*direct\s+only", log, re.IGNORECASE))
# In this demo we expect at least one chunk served via the local helper.
strategy_ok = helper_lane and not direct_only

summary = {
    "ok": bool(ok and sha_ok and rc == 0 and strategy_ok),
    "sha256_match": sha_ok,
    "size_match": ok,
    "slipstream_exit": rc,
    "run_dir": str(run),
    "test_mode": "demo-asymmetric-auto",
    "bytes": dst.stat().st_size if dst.exists() else 0,
    "log_suggests_direct_only": direct_only,
    "log_mentions_helper_lane": helper_lane,
    "note": "Expect relay: origin throttles client GETs only; helper upstream is unthrottled.",
}
(run / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
print(json.dumps(summary, indent=2))
PY

echo ""
echo "Run directory: $RUN"
echo "Latest symlink:  $RUN_ROOT/latest-demo-asym"
echo "Summary:         $RUN/summary.json"
