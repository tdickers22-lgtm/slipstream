#!/usr/bin/env bash
# Local integration test: origin + coordinator + helper + slipstream.
#
#   ./scripts/run_local_stack_test.sh              # 2 MiB, --mode auto (often direct-only)
#   ./scripts/run_local_stack_test.sh helpers    # ~24 MiB, --mode helpers (relay)
#   ./scripts/run_local_stack_test.sh auto-large # 120 MiB zeros, --mode auto (planner may use helpers)
#   ./scripts/run_local_stack_test.sh helpers-large # 200 MiB zeros, --mode helpers (stress relay)
#
# Honest "relay wins" demo (asymmetric origin — see script header):
#   ./scripts/demo_relay_beats_direct.sh
#
# Artifacts:  $REPO/.slipstream-local-runs/run-<timestamp>/
# Latest link: $REPO/.slipstream-local-runs/latest  ->  same directory
# Summary:     .../summary.json  (for "check" without screenshots)
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO" || exit 1

MODE="${1:-auto}"
case "$MODE" in
  auto|helpers|auto-large|helpers-large) ;;
  *) echo "usage: $0 [auto|helpers|auto-large|helpers-large]"; exit 2 ;;
esac

test -f "$REPO/scripts/local_origin_range.py" || {
  echo "missing $REPO/scripts/local_origin_range.py"
  exit 1
}
command -v slipstream >/dev/null || {
  echo "slipstream not on PATH (try: pip install -e .)"
  exit 1
}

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

RUN_ROOT="$REPO/.slipstream-local-runs"
RUN="$RUN_ROOT/run-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$RUN"

case "$MODE" in
  auto)
    dd if=/dev/urandom of="$RUN/source.bin" bs=1048576 count=2 2>/dev/null
    SLIP_ARGS=(--mode auto)
    ;;
  helpers)
    MB=24
    dd if=/dev/urandom of="$RUN/source.bin" bs=1048576 count="$MB" 2>/dev/null
    SLIP_ARGS=(--mode helpers --chunk-size 4m)
    ;;
  auto-large)
    # >100 MiB so auto-mode skip-heuristics rarely suppress helper discovery; zeros = fast dd.
    dd if=/dev/zero of="$RUN/source.bin" bs=1048576 count=120 2>/dev/null
    SLIP_ARGS=(--mode auto)
    ;;
  helpers-large)
    dd if=/dev/zero of="$RUN/source.bin" bs=1048576 count=200 2>/dev/null
    SLIP_ARGS=(--mode helpers --chunk-size 8m)
    ;;
esac

export ORIGIN_FILE="$RUN/source.bin" ORIGIN_PORT=19998
python3 "$REPO/scripts/local_origin_range.py" >"$RUN/origin.log" 2>&1 &
PID_O=$!

echo '["http://127.0.0.1:18081"]' > "$RUN/helpers.json"
export SLIPSTREAM_TELEMETRY_FILE="$RUN/events.jsonl"
export SLIPSTREAM_BILLING_LOG="$RUN/billing.jsonl"
export SLIPSTREAM_TENANT_ID="local-stack-test"

# Helper must be allowed to fetch from loopback origin (SSRF policy).
SLIPSTREAM_ALLOW_PRIVATE_TARGETS=1 PORT=18081 slipstream-helper >"$RUN/helper.log" 2>&1 &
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
  slipstream "$URL" -o "$RUN/download.bin" -f "${SLIP_ARGS[@]}" 2>&1 | tee "$RUN/slipstream.log"
RC=${PIPESTATUS[0]}
set -e

ln -sfn "$RUN" "$RUN_ROOT/latest"

export SCRIPT_MODE="$MODE"
export SCRIPT_RC="$RC"

python3 <<PY
import hashlib, json, os, pathlib, re

run = pathlib.Path("$RUN")
mode = os.environ.get("SCRIPT_MODE", "auto")
rc = int(os.environ.get("SCRIPT_RC", "1"))
src = run / "source.bin"
dst = run / "download.bin"
log = (run / "slipstream.log").read_text(errors="replace") if (run / "slipstream.log").exists() else ""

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

# Helper lane lines look like: lane 127.0.0.1:18081: N chunk(s)
helper_mentions = bool(re.search(r"lane\s+[^\n]*18081", log))
direct_only = "direct only" in log.lower() or "planner: direct only" in log.lower()

events = 0
p = run / "events.jsonl"
if p.exists():
    events = sum(1 for _ in p.open())

bill = 0
p = run / "billing.jsonl"
if p.exists():
    bill = sum(1 for _ in p.open())

base_ok = bool(ok and sha_ok and rc == 0)
if mode in ("helpers", "helpers-large"):
    overall_ok = base_ok and helper_mentions
else:
    overall_ok = base_ok

if mode in ("helpers", "helpers-large"):
    note = "helpers mode: ok requires a lane line containing 18081 (relay)"
elif mode == "auto-large":
    note = "120 MiB auto: planner may use hybrid/helpers (not required for ok)"
else:
    note = "small auto: often direct-only (expected)"

summary = {
    "ok": overall_ok,
    "sha256_match": sha_ok,
    "size_match": ok,
    "slipstream_exit": rc,
    "run_dir": str(run),
    "test_mode": mode,
    "bytes": dst.stat().st_size if dst.exists() else 0,
    "telemetry_events": events,
    "billing_lines": bill,
    "log_suggests_direct_only": direct_only,
    "log_mentions_helper_lane": helper_mentions,
    "note": note,
}
(run / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
print(json.dumps(summary, indent=2))
PY

echo ""
echo "Latest symlink: $RUN_ROOT/latest"
echo "Summary file:   $RUN/summary.json"
echo "Say: check local run   (assistant reads summary.json)"
