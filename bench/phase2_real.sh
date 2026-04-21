#!/bin/bash
# Slipstream v2 real-world trial harness.
#
# Writes every run under bench/runs/<timestamp>/ and updates
# bench/runs/latest to point at the newest run. Priors are kept at
# ~/.slipstream/priors.json (the canonical default) so they survive
# across runs and the planner can actually learn from prior transfers.
#
# Usage:
#   ./bench/phase2_real.sh
#   SLIPSTREAM_TRIAL_URL=<url> ./bench/phase2_real.sh
set -uo pipefail

REPO=$(cd "$(dirname "$0")/.." && pwd)
TS=$(date +%Y%m%d-%H%M%S)
WORK="$REPO/bench/runs/$TS"
LATEST="$REPO/bench/runs/latest"
mkdir -p "$WORK/downloads" "$WORK/peer-cache" "$REPO/bench/runs"
LOG="$WORK/trial.log"

# From this point on, mirror all stdout+stderr to the log.
exec > >(tee -a "$LOG") 2>&1

# Update the "latest" convenience link.
rm -rf "$LATEST"
ln -s "$TS" "$LATEST" 2>/dev/null || cp -R "$WORK" "$LATEST"

DEFAULT_CANDIDATES=(
    "https://www.python.org/ftp/python/3.12.7/Python-3.12.7.tgz"
    "https://ftp.riken.jp/Linux/kernel.org/linux/kernel/v6.x/linux-6.1.tar.xz"
    "https://dl.google.com/go/go1.23.2.darwin-arm64.tar.gz"
    "https://ash-speed.hetzner.com/100MB.bin"
)

# For a "does v2 beat curl by a lot on big files?" test, override with e.g.:
#   SLIPSTREAM_TRIAL_URL=https://cdimage.debian.org/debian-cd/current/amd64/iso-dvd/debian-12.8.0-amd64-DVD-1.iso
#   SLIPSTREAM_TRIAL_URL=https://ftp.riken.jp/Linux/kernel.org/linux/kernel/v6.x/linux-6.6.tar.xz  (~140 MB)
#   SLIPSTREAM_TRIAL_URL=https://releases.ubuntu.com/24.04.1/ubuntu-24.04.1-live-server-amd64.iso (~3 GB, kill Ctrl+C when bored)
# Plan for at least 3-5 minutes on anything > 500 MB; raise the curl --max-time
# ceiling below if you're testing a multi-GB file.

pick_url() {
    for candidate in "$@"; do
        code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 8 -I -L "$candidate" 2>/dev/null || echo "000")
        if [ "$code" = "200" ] || [ "$code" = "206" ]; then
            echo "$candidate"
            return 0
        fi
    done
    return 1
}

if [ -n "${SLIPSTREAM_TRIAL_URL:-}" ]; then
    URL="$SLIPSTREAM_TRIAL_URL"
else
    echo "[auto-url] probing candidate sources..."
    URL=$(pick_url "${DEFAULT_CANDIDATES[@]}") || {
        echo "[abort] no candidate URL reachable; set SLIPSTREAM_TRIAL_URL to something you can reach"
        exit 2
    }
    echo "[auto-url] picked: $URL"
fi

VENV_BIN="$REPO/venv/bin"
COORD_URL="${SLIPSTREAM_COORDINATOR:-https://coordinator-unused-and-thats-fine.invalid}"

echo "[cfg] run dir:    $WORK"
echo "[cfg] target URL: $URL"
echo "[cfg] coordinator: $COORD_URL"
echo "[cfg] priors:     ${SLIPSTREAM_PRIORS:-$HOME/.slipstream/priors.json}"

echo
echo "--- Fly helper liveness + auth check ---"
for H in "https://slipstream-helper-tdickers.fly.dev" \
         "https://slipstream-helper-tdickers-2.fly.dev" \
         "https://slipstream-helper-tdickers-3.fly.dev"; do
    health=$(curl -s --max-time 6 -o /dev/null -w "%{http_code}" "$H/health" || echo "fail")
    # Test /fetch with the user's current SLIPSTREAM_SECRET. Status 206
    # = range works, 200 = full GET returned, 401 = auth mismatch,
    # 400 = SSRF or URL reject, 502 = upstream problem, etc.
    # Probe the helper with the ACTUAL trial URL so we test the same code
    # path the trials will hit. Using a random public URL risks 502 from
    # servers that return 200 OK instead of 206 Partial Content.
    enc_url=$(python3 -c "import urllib.parse,sys; print(urllib.parse.quote(sys.argv[1], safe=''))" "$URL")
    fetch=$(curl -s --max-time 8 -o /dev/null -w "%{http_code}" \
        -H "Authorization: Bearer ${SLIPSTREAM_SECRET:-}" \
        "$H/fetch?url=$enc_url&start=0&end=1023" \
        || echo "fail")
    echo "  $H -> health=$health fetch(auth'd)=$fetch"
done
if [ -z "${SLIPSTREAM_SECRET:-}" ]; then
    echo "  [warn] SLIPSTREAM_SECRET is unset in this shell; planner-fly trials"
    echo "         will send no Bearer token. If your Fly helpers require auth,"
    echo "         helper chunks will 401 and the trial will collapse to direct."
fi

echo
pf_head=$(curl -s -o /dev/null -w "%{http_code}" --max-time 12 -I -L "$URL" || echo "000")
pf_range=$(curl -s -o /dev/null -w "%{http_code}" --max-time 12 -L -H "Range: bytes=0-1023" "$URL" || echo "000")
echo "[pre-flight] HEAD  $URL -> $pf_head"
echo "[pre-flight] RANGE $URL -> $pf_range"
if [[ ! "$pf_head" =~ ^(200|206|301|302|303|307|308|403)$ ]] && [[ ! "$pf_range" =~ ^(200|206|403)$ ]]; then
    echo "[abort] source URL is not reachable (HEAD=$pf_head RANGE=$pf_range); pick a different SLIPSTREAM_TRIAL_URL"
    exit 2
fi

env SLIPSTREAM_ALLOW_PRIVATE_TARGETS=1 \
    SLIPSTREAM_SECRET="" \
    PORT=9201 \
    SLIPSTREAM_CACHE_DIR="$WORK/peer-cache" \
    "$VENV_BIN/slipstream-helper" >"$WORK/peer.log" 2>&1 &
PEER_PID=$!
cleanup() { kill "$PEER_PID" 2>/dev/null || true; wait 2>/dev/null || true; }
trap cleanup EXIT

for _ in 1 2 3 4 5; do
    curl -sf http://127.0.0.1:9201/health >/dev/null && break || sleep 0.5
done
echo
curl -s http://127.0.0.1:9201/health | python3 -m json.tool
curl -s http://127.0.0.1:9201/self-probe?bytes=1024 -o "$WORK/self-probe-out" \
  -w "[peer self-probe] http=%{http_code} size=%{size_download}B time=%{time_total}s\n"

echo
echo "--- baseline: curl ---"
# Override max-time via CURL_MAX_TIME=600 for multi-GB test files.
CURL_MAX_TIME="${CURL_MAX_TIME:-180}"
curl_start=$(python3 -c 'import time; print(time.monotonic())')
curl -sf --max-time "$CURL_MAX_TIME" "$URL" -o "$WORK/downloads/curl.bin"
curl_rc=$?
curl_end=$(python3 -c 'import time; print(time.monotonic())')
curl_time=$(python3 -c "print(f'{${curl_end}-${curl_start}:.2f}')")
if [ $curl_rc -ne 0 ] || [ ! -f "$WORK/downloads/curl.bin" ]; then
    echo "[curl] failed, cannot continue"
    exit 3
fi
curl_sha=$(shasum -a 256 "$WORK/downloads/curl.bin" | awk '{print $1}')
curl_size=$(stat -f%z "$WORK/downloads/curl.bin")
echo "[curl] size=${curl_size}B sha=${curl_sha} time=${curl_time}s"

run_trial() {
    local name="$1"; shift
    local out="$WORK/downloads/slip-$name.bin"
    rm -f "$out" "$out.part" "$out.part.manifest.json"
    echo
    echo "--- trial: $name ---"
    local t0 t1 dt sha size mark
    t0=$(python3 -c 'import time; print(time.monotonic())')
    "$VENV_BIN/slipstream" "$@" "$URL" -o "$out" -f 2>&1 | tail -25
    t1=$(python3 -c 'import time; print(time.monotonic())')
    dt=$(python3 -c "print(f'{${t1}-${t0}:.2f}')")
    if [ -f "$out" ]; then
        sha=$(shasum -a 256 "$out" | awk '{print $1}')
        size=$(stat -f%z "$out")
        if [ "$sha" = "$curl_sha" ] && [ "$size" = "$curl_size" ]; then
            mark="PASS"
        else
            mark="MISMATCH"
        fi
        echo "[$name] size=${size}B sha=${sha} time=${dt}s integrity=${mark}"
    else
        echo "[$name] (no output file produced) time=${dt}s"
    fi
}

export SLIPSTREAM_COORDINATOR="$COORD_URL"
export SLIPSTREAM_TELEMETRY_FILE="$WORK/events.jsonl"

run_trial direct-only        --mode direct
run_trial legacy-with-peer   --mode auto --peer http://127.0.0.1:9201
run_trial planner-with-peer  --mode auto --planner --peer http://127.0.0.1:9201

# Probe each Fly helper and only include the reachable ones. Shows the
# user their actual fleet state before trials run.
LIVE=()
for H in "https://slipstream-helper-tdickers.fly.dev" \
         "https://slipstream-helper-tdickers-2.fly.dev" \
         "https://slipstream-helper-tdickers-3.fly.dev"; do
    if curl -s --max-time 5 -o /dev/null -w "%{http_code}" "$H/health" | grep -q "^200$"; then
        LIVE+=("\"$H\"")
    fi
done
if [ ${#LIVE[@]} -gt 0 ]; then
    printf '[%s]' "$(IFS=,; echo "${LIVE[*]}")" > "$WORK/live-helpers.json"
    echo "[bench] using ${#LIVE[@]} reachable Fly helper(s) for planner-fly trials"
else
    echo '[]' > "$WORK/live-helpers.json"
    echo "[bench] no Fly helpers reachable"
fi

SLIPSTREAM_HELPERS="$WORK/live-helpers.json" PORT=9202 \
  "$VENV_BIN/slipstream-coordinator" >"$WORK/coord.log" 2>&1 &
COORD_PID=$!
cleanup() {
    kill "$PEER_PID" "$COORD_PID" 2>/dev/null || true
    wait 2>/dev/null || true
}
trap cleanup EXIT
for _ in 1 2 3 4 5; do
    curl -sf http://127.0.0.1:9202/health >/dev/null && break || sleep 0.5
done

SLIPSTREAM_COORDINATOR=http://127.0.0.1:9202 \
  run_trial planner-fly-plus-peer --mode auto --planner --peer http://127.0.0.1:9201

# Honest "what do the helpers actually deliver?" trial. Forces --mode
# helpers so the planner's slow-relay filter can't drop them, AND forces
# a 16m chunk size so we don't get one-chunk-per-helper stragglers.
SLIPSTREAM_COORDINATOR=http://127.0.0.1:9202 \
  run_trial forced-all-helpers --mode helpers --planner --chunk-size 16m

echo
echo "=== summary ==="
echo "url:  $URL ($curl_size B, sha=$curl_sha)"
echo "curl: ${curl_time}s"
grep -E "^\[(direct-only|legacy-with-peer|planner-with-peer|planner-fly-plus-peer|forced-all-helpers)\]" "$LOG" | grep "integrity" \
    | sed 's/^/  /'

echo
echo "--- telemetry event counts ---"
python3 <<PY
import json, collections
kinds = collections.Counter()
try:
    with open("$WORK/events.jsonl") as f:
        for line in f:
            kinds[json.loads(line)["kind"]] += 1
except FileNotFoundError:
    pass
print(dict(kinds))
PY

echo
echo "--- priors (canonical ~/.slipstream/priors.json) ---"
python3 <<PY
import json, os
path = os.environ.get("SLIPSTREAM_PRIORS") or os.path.expanduser("~/.slipstream/priors.json")
try:
    data = json.load(open(path))
    for k, v in data.items():
        print(f'  {k}: {v["mbps"]:.1f} Mbps, rtt {v["rtt_ms"]:.0f} ms, {v["trials"]} trials')
except FileNotFoundError:
    print("  (no priors file yet)")
PY

# Extract a machine-readable summary so other tools can compare runs.
# Dedupes by trial name so the summary block's echo doesn't double-count.
python3 <<PY >"$WORK/summary.json"
import json, re, sys
seen = {}
try:
    log = open("$LOG").read()
except FileNotFoundError:
    log = ""
for m in re.finditer(
    r"\[(direct-only|legacy-with-peer|planner-with-peer|planner-fly-plus-peer|forced-all-helpers|curl)\] (.*)",
    log,
):
    name, rest = m.group(1), m.group(2)
    if name in seen:
        continue
    row = {"trial": name}
    for kv in re.findall(r"(\w+)=(\S+)", rest):
        row[kv[0]] = kv[1]
    seen[name] = row
json.dump(
    {"url": "$URL", "curl_sha": "$curl_sha", "trials": list(seen.values())},
    indent=2, sort_keys=True, fp=sys.stdout,
)
PY

echo
echo "[done] run dir: $WORK"
echo "[done] latest:  $LATEST"
