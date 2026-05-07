# Slipstream

An adaptive transfer optimizer for the long internet.

Slipstream optimizes large object movement. For downloads, it probes the ordinary direct path and any configured helper paths, then fetches byte ranges through the fastest safe lanes. For uploads, it can use a direct single `PUT` for generic targets or a chunked, hashed, resumable `Content-Range` upload when the receiver is Slipstream-aware. In both directions, the goal is the same: choose the fastest safe communication lane for this file right now.

The hard ceiling is your own local link: downlink for downloads, uplink for uploads. The win is converting a latency-bottlenecked single stream into a bandwidth-bottlenecked parallel transfer when the direct path leaves capacity unused — specifically, when your direct path to a source is long-haul and one of your helpers is geographically closer to it.

This repository includes a CLI client, a local daemon for browser/OS handoff, a helper service, a Slipstream-aware upload receiver, and a coordinator. It is designed to work with whatever infrastructure you have: a hobby Fly.io free-tier fleet, a $21/month three-VPS setup, LAN devices, or any combination.

## What's in v2

v2 replaces the v1 heuristic lane picker with a full completion-time planner and adds a set of features that make the system robust on a small/noisy helper fleet. **The v2 planner is the default** for the CLI, uploads, and daemon jobs. Use `--no-planner` or `SLIPSTREAM_PLANNER=0` to force the legacy v1 lane picker (for benchmarking or A/B tests).

- **Completion-time planner.** Builds candidate plans (direct-only, each helper solo, hybrid mixes) and picks the one that minimizes estimated wall-clock time, not raw Mbps. Horizon-aware: tiny / medium / large files get different exploration budgets.
- **LAN peer mode.** A peer is just a `slipstream-helper` running on another device in your LAN. The client discovers it via `--peer URL` (or `SLIPSTREAM_PEERS`, or `~/.slipstream/peers.json`), probes both legs (source→peer, peer→you), and treats it as a `LOCAL_PEER` lane. Loopback peers (`127.0.0.1`) are auto-detected and kept out of hybrid plans, since they share the target's uplink and can't add bandwidth.
- **Persistent priors.** `~/.slipstream/priors.json` EMAs post-transfer throughput per `(destination host, lane)` so the planner stops from zero less often. Cache-hit bytes are excluded from prior updates so peer caches don't inflate their apparent throughput.
- **Live replanner.** While a transfer runs, watches per-lane chunk throughput and retires lanes whose real rate is far below the fastest lane. Prevents stragglers on small/noisy helpers.
- **Structured telemetry.** `--telemetry-file` (or `SLIPSTREAM_TELEMETRY_FILE`) writes JSONL events: `transfer.started`, `plan.selected` (with the top alternatives and expected times), `plan.replanned`, `transfer.completed`. Replayable for offline analysis.
- **Coordinator control-plane priors.** The coordinator can rank helpers by metadata, ASN/region hints, route outcomes, helper health reports, load, trust, and price policy. The local planner still makes the final decision after probing.
- **Cache-aware helper lanes.** Helper probes ask `/cache` for the first probe range, label cache-hot helpers as cache-assisted lanes, and keep cache-hit bytes out of future origin-throughput priors.
- **Malleable infrastructure.** Every combination of `{coordinator absent, helpers.json empty, dead helper entries, 0 peers, N peers}` works. Missing pieces degrade gracefully instead of failing.

See `bench/phase2_real.sh` for a reproducible harness that exercises all four lane configurations end-to-end.

**Blueprint checklist:** [docs/blueprint-coverage.md](docs/blueprint-coverage.md) is the **canonical** v2 theme checklist (every row Done or N/A, with code pointers). Treat [docs/slipstream-perfect-version-roadmap.md](docs/slipstream-perfect-version-roadmap.md) as the original roadmap snapshot; if they disagree, trust the blueprint checklist. **Risk-aware planning:** set `SLIPSTREAM_PLANNER_RISK_LAMBDA` (e.g. `0.15`) to rank plans by mean time plus λ·√Var(T) when probe noise is high (see `slipstream/planner/objective.py`).

## Architecture

```
                          coordinator (returns list of helpers)
                               │
                               ▼
   client ────── GET /helpers ─┘
      │
      │ download scheduler:
      │ direct source Range GET + helper/fetch Range GETs
      ▼
   ┌──────────┐   ┌──────────┐   ┌──────────┐
   │ helper 1 │   │ helper 2 │   │ helper N │    (VPSes near the source)
   └────┬─────┘   └────┬─────┘   └────┬─────┘
        │              │              │
        │  Range: bytes=X-Y  (each with its own slice)
        ▼              ▼              ▼
                  ┌──────────┐
                  │  source  │         (origin HTTP server, any range-supporting URL)
                  └──────────┘

   sender ─────── upload scheduler ─────── receiver
      │          direct Content-Range PUT      ▲
      └──────── helper/upload relay lanes ─────┘
```

- **Client** HEADs the source URL, probes the direct path and helper paths, chooses `auto`, `direct`, `hybrid`, or `helpers` lanes, splits the file into chunks, and lets lanes pull from a shared queue. Finished chunks are written at their offset using `pwrite` and recorded in a resumable manifest.
- **Upload client** probes helper relay capacity, chooses direct/helper/hybrid upload lanes, splits local files into chunks, sends `Content-Range: bytes X-Y/size` PUTs, records per-chunk SHA-256, and resumes from upload manifests.
- **Local daemon** exposes `POST /downloads` and `POST /uploads` on `127.0.0.1:8765` so integrations can hand normal transfers to Slipstream while it is running.
- **Helper** is a streaming proxy with an optional chunk cache: `/probe` times a small ranged fetch from the source, `/fetch?url=&start=&end=` serves a cached public chunk or issues `Range: bytes=start-end`, `/upload-probe` measures client-to-helper upload capacity, `/upload` relays chunked upload PUTs, and `/cache` reports cache hits.
- **Receiver** accepts whole-file PUTs and Slipstream chunked PUTs, validates chunk hashes, assembles byte ranges, and finalizes the file once all ranges arrive.
- **Coordinator** returns ranked helper recommendations from `helpers.json` plus optional metadata, route outcomes, helper reports, ASN/region hints, trust filters, and price policy. The client still probes and owns the final lane choice.
- **Planner (v2)** runs client-side. Given probe results + persisted priors, enumerates candidate plans, scores each for expected completion time, picks the minimum, and emits telemetry. Excludes loopback peers from hybrid plans and drops relays whose measured throughput is dramatically below direct.

Helpers fetch source URLs and relay upload bytes themselves, so they can see requested public download bytes and any upload bytes routed through them. Use helpers you operate or trust.

## Quickstart (local dry-run)

```bash
git clone https://github.com/tdickers22-lgtm/slipstream
cd slipstream
python3 -m venv venv && . venv/bin/activate
pip install -e .

# Start a coordinator and one helper locally.
echo '["http://localhost:8001"]' > helpers.json
SLIPSTREAM_HELPERS=helpers.json slipstream-coordinator &
slipstream-helper &

# Download something.
slipstream https://releases.ubuntu.com/24.04/ubuntu-24.04.1-live-server-amd64.iso

# Try receiver-aware uploads locally.
SLIPSTREAM_RECEIVER_DIR=/tmp/slipstream-receiver slipstream-receiver &
printf 'hello slipstream\n' > sample.txt
slipstream upload sample.txt http://localhost:8770/sample.txt --mode direct
```

This local test won't be faster than `curl` — you need helpers *near the source* for the win. See [Deployment](#deployment).

## Local validation

Use the local harness when changing planner, helper, coordinator, or manifest behavior. It starts a stdlib Range origin, one helper, and one coordinator, then writes a machine-readable summary under `.slipstream-local-runs/`.

```bash
# Fast smoke test; auto usually goes direct for a tiny local file.
./scripts/run_local_stack_test.sh

# Force relay coverage through the helper.
./scripts/run_local_stack_test.sh helpers

# Larger fixtures for planner and relay stress.
./scripts/run_local_stack_test.sh auto-large
./scripts/run_local_stack_test.sh helpers-large

# Print the latest summary.json result.
python3 scripts/check_last_local_run.py
```

To prove the relay can beat direct without a real distant origin, run:

```bash
./scripts/demo_relay_beats_direct.sh
```

That demo throttles only client-to-origin Range GETs via `ORIGIN_SLOW_PATH_BPS`; the helper opts into `X-Slipstream-Helper: 1` with `SLIPSTREAM_HELPER_SEND_UPSTREAM_HINT=1`, so the same local origin can model a helper with a better upstream path. Keep this marker off for normal public-origin transfers unless you operate the origin and want that distinction.

## Deployment

Slipstream deploys on whatever infrastructure you have. The three common shapes, in order of cost:

### Option A — Fly.io free-tier fleet (recommended starter)

Each helper is a `shared-cpu-1x` Fly machine running the included `Dockerfile`. The `fly.toml` in this repo uses `min_machines_running = 1` and `auto_stop_machines = 'off'` so helpers stay warm and respond instantly to probes. One helper per region, pick regions close to the sources you typically pull from.

```bash
fly launch --copy-config --no-deploy  # uses the repo's Dockerfile + fly.toml
fly secrets set SLIPSTREAM_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
fly deploy
fly regions add syd  # or iad, fra, nrt, etc.
```

Repeat for each region you want a helper in, then list the resulting URLs in your `helpers.json`. Fly free-tier bandwidth is 160 GB/month outbound, which is plenty for personal use but worth watching if you start relaying everything through helpers.

### Option B — Self-hosted VPSes (~$21/month)

Three small VPSes in chosen regions plus a tiny coordinator:

| Role          | Region           | Provider  | Approx. cost |
| ------------- | ---------------- | --------- | ------------ |
| Helper 1      | US East (Ashburn)| Hetzner   | $5 / month   |
| Helper 2      | EU (Falkenstein) | Hetzner   | $5 / month   |
| Helper 3      | Asia (Singapore) | Vultr     | $6 / month   |
| Coordinator   | any              | Hetzner   | $5 / month   |
| Receiver      | your storage side| any       | optional     |
|               |                  | **Total** | **~$21/mo**  |

One-time domain or subdomain setup: ~$10/year.

### Option C — Zero helpers, just LAN peers

Slipstream is still useful as a resumable-download CLI with LAN peer support even without any remote helpers. Install it on two or more devices on your network and use `--peer http://<lan-ip>:8001` to turn any idle device into a relay. Useful when the target device is on weak Wi-Fi but you have another machine on Ethernet.

See [LAN helpers on the same Wi‑Fi](#lan-helpers-on-the-same-wi-fi-operator) for advertise/discover flows, mDNS, and pairing.

---

## LAN helpers on the same Wi‑Fi (operator)

Goal: another laptop or desktop on your LAN runs `slipstream-helper`; your download machine finds it without hand-typing IPs, then you approve it once so it stays trusted.

### On the helper machine (the “stronger” box)

1. Install Slipstream and optional mDNS (recommended so peers show up without relying only on UDP broadcast):

   ```bash
   pip install -e ".[lan]"   # or: pip install slipstream zeroconf
   ```

2. Run the helper bound to your LAN address (not only `127.0.0.1`), with advertisement enabled:

   ```bash
   export SLIPSTREAM_PEER_ADVERTISE=1          # UDP broadcast on port 8787 (default)
   export SLIPSTREAM_PEER_MDNS=1               # default; set to 0 to disable mDNS registration
   export SLIPSTREAM_HELPER_HOST=192.168.1.42 # or your real LAN IP / hostname
   export PORT=8001
   export SLIPSTREAM_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
   slipstream-helper
   ```

   Optional: set `SLIPSTREAM_HELPER_PUBLIC_URL=http://192.168.1.42:8001` if the auto-detected URL is wrong.

3. Clients will hit `GET /health` on that URL. Use the same `SLIPSTREAM_SECRET` when pairing from clients that require auth.

### On the download machine (your laptop)

1. **Discover** (UDP + mDNS if `zeroconf` is installed):

   ```bash
   slipstream peers discover
   ```

2. **Pair** (health-check + save to `~/.slipstream/peers.json`):

   ```bash
   slipstream peers pair http://192.168.1.42:8001 --secret "$SLIPSTREAM_SECRET" --name "living-room-box"
   ```

   Or use the local daemon: `GET /peers/discover` and `POST /peers/pair` with the same JSON body. The macOS menubar agent (**Discover Wi‑Fi helpers…**) calls the same API.

3. **Run transfers** with peers in the pool:

   ```bash
   slipstream "$URL" --planner --peer http://192.168.1.42:8001
   ```

   You can also set `SLIPSTREAM_PEERS` or edit `~/.slipstream/peers.json` instead of repeating `--peer`.

### Environment reference (LAN + policy + tuning)

| Variable | Role |
| -------- | ---- |
| `SLIPSTREAM_PEER_ADVERTISE` | `1` / `true`: helper answers UDP discovery and (with `zeroconf`) registers `_slipstream._tcp` mDNS. |
| `SLIPSTREAM_PEER_MDNS` | `1` (default): register mDNS when advertising; set `0` to keep UDP-only. |
| `SLIPSTREAM_PEER_DISCOVERY_PORT` | UDP port for broadcast discovery (default `8787`). |
| `SLIPSTREAM_REQUIRE_HTTPS_HELPERS` | `1`: drop `http://` helper URLs from the coordinator list so relays use TLS only. |
| `SLIPSTREAM_BIND_ADDRESSES` | Comma-separated local IPs — one **parallel direct lane** per address (multi‑WAN / multi‑NIC). When set, unbound direct probes are skipped for that run. |
| `SLIPSTREAM_DOWNLINK_CAP_MBPS` | Optional download cap for planner scoring. Set this to your measured downlink, e.g. `110`, when benchmarking on a known home link. |
| `SLIPSTREAM_UPLINK_CAP_MBPS` | Optional upload cap for planner scoring. |
| `SLIPSTREAM_WHOLEFILE_GZIP` | `auto` / `on` / `off` — selective gzip for **whole-file** direct downloads only (sources without byte ranges). |
| `SLIPSTREAM_COMPRESS_THRESHOLD` | `0.0`–`1.0` compressibility bar for `auto` whole-file gzip (default `0.12`). |
| `SLIPSTREAM_HELPER_SEND_UPSTREAM_HINT` | `1`: helper adds `X-Slipstream-Helper: 1` on upstream Range GETs for private origins or the asymmetric local demo. |
| `SLIPSTREAM_COORDINATOR_TOKEN` | Optional bearer token for coordinator `POST /helpers/reports` helper-health metadata ingestion. |

### Finder / Explorer / desktop shortcuts

Generate helper scripts and platform-specific setup steps:

```bash
slipstream shell install
slipstream shell paths
```

On macOS this prints an Automator **Quick Action** recipe that runs the installed shell script against URLs (same daemon as the browser extension).

---

For options A and B the helper-side setup below applies. For option C only, you can skip the remote coordinator/VPS sections.

### 1. Generate a shared secret

```bash
python -c 'import secrets; print(secrets.token_urlsafe(32))'
```

Keep this. Helpers and clients both need it.

### 2. Provision each helper VPS

On each helper VPS (fresh Ubuntu/Debian):

```bash
sudo -E env SLIPSTREAM_SECRET="paste-secret-here" \
    bash deploy/setup-helper.sh
```

The script creates a `slipstream` user, installs the package into a venv, writes a systemd unit, and starts it. The helper listens on port 8001.

Put it behind a reverse proxy with TLS (Caddy is the lowest-friction option):

```caddyfile
# /etc/caddy/Caddyfile
helper-us-east.yourdomain.com {
    reverse_proxy localhost:8001
}
```

Caddy auto-provisions Let's Encrypt certs.

Helper caching is enabled by default under `/tmp/slipstream-cache` with a 10 GB
limit. Tune it per helper:

```bash
export SLIPSTREAM_CACHE_DIR=/var/cache/slipstream
export SLIPSTREAM_CACHE_MAX_BYTES=$((50 * 1024 * 1024 * 1024))
```

Helpers only cache range chunks when the source response looks public and
validator-backed (`ETag`, `Last-Modified`, `public`, or `immutable`) and avoids
query-string URLs unless `SLIPSTREAM_CACHE_SIGNED_URLS=1` is set.

### 3. Provision the coordinator VPS

```bash
sudo -E bash deploy/setup-coordinator.sh
```

Edit `/etc/slipstream/helpers.json` with your helper URLs:

```json
[
    "https://helper-us-east.yourdomain.com",
    "https://helper-eu.yourdomain.com",
    "https://helper-sg.yourdomain.com"
]
```

Restart: `sudo systemctl restart slipstream-coordinator`.

Put it behind Caddy too, on e.g. `coordinator.yourdomain.com`.

### 4. Optional Slipstream-aware receiver

Run `slipstream-receiver` anywhere you want optimized uploads to land:

```bash
export SLIPSTREAM_RECEIVER_DIR=/srv/slipstream-uploads
PORT=8770 slipstream-receiver
```

Put it behind TLS with Caddy:

```caddyfile
uploads.yourdomain.com {
    reverse_proxy localhost:8770
}
```

The receiver advertises `Slipstream-Upload: content-range`, accepts chunked
`PUT` uploads, validates `X-Slipstream-Chunk-SHA256`, and assembles the final
file once every byte range has arrived.

### 5. Point your client at it

```bash
export SLIPSTREAM_COORDINATOR=https://coordinator.yourdomain.com
export SLIPSTREAM_SECRET=paste-secret-here
slipstream https://example.com/big-file.iso
slipstream upload large.bin https://uploads.yourdomain.com/large.bin
```

## Usage

```
slipstream <url> [-o OUTPUT] [-c COORDINATOR_URL] [-s SECRET] [options]

  SLIPSTREAM_COORDINATOR   base URL of the coordinator
  SLIPSTREAM_SECRET        shared secret (Bearer token) for helper auth
```

Useful options:

```bash
# Default: probe and choose direct, helper, or hybrid lanes automatically.
slipstream "$URL"

# Product presets tune the auto path without memorizing low-level flags.
slipstream "$URL" --product-model turbo
slipstream "$URL" --product-model direct

# Force a strategy when benchmarking or debugging.
slipstream "$URL" --mode direct
slipstream "$URL" --mode hybrid
slipstream "$URL" --mode helpers

# v2 planner is on by default; JSONL event logging (optional).
slipstream "$URL" --telemetry-file ~/.slipstream/events.jsonl
# Legacy v1 lane picker only:
# slipstream "$URL" --no-planner

# v2: add a LAN peer (repeatable, or set SLIPSTREAM_PEERS / ~/.slipstream/peers.json).
slipstream "$URL" --planner --peer http://192.168.1.42:8001

# Discover and approve LAN peers that advertise themselves.
slipstream peers discover
slipstream peers pair http://192.168.1.42:8001 --secret "$SLIPSTREAM_SECRET"

# Install Finder / Explorer helper scripts (see LAN helpers section).
slipstream shell install

# Write a final receipt with artifact SHA-256, lane metrics, and optional HMAC signature.
SLIPSTREAM_MANIFEST_KEY="$(openssl rand -base64 32)" slipstream "$URL" --receipt
slipstream receipts verify ./downloaded-file.slipstream-receipt.json

# Control daemon-managed transfers from the CLI.
slipstream jobs list
slipstream jobs pause <job-id>
slipstream jobs resume <job-id>

# Select the best N helpers after destination-specific probing. Probing runs
# automatically when --max-helpers selects a subset of the coordinator list.
slipstream "$URL" --max-helpers 3

# Override automatic chunk sizing. Default auto favors long-haul chunks large
# enough to avoid connection/setup overhead.
slipstream "$URL" --chunk-size 32m

# Change or disable the helper fetch probe used for scoring.
slipstream "$URL" --probe-bytes 512k
slipstream "$URL" --probe-helpers
slipstream "$URL" --no-helper-probe

# Resumable downloads are on by default through OUTPUT.part.manifest.json.
slipstream "$URL" --no-resume
```

Exit codes: `0` success, `2` precondition failed (no content-length, no usable requested lane, source error).

### Uploads

```
slipstream upload <file> <url> [-c COORDINATOR_URL] [-s SECRET] [options]
slipstream-upload <file> <url> [options]
```

Upload modes:

```bash
# Default: use chunked optimization if the receiver advertises it, otherwise
# fall back to a direct single PUT.
slipstream upload large.bin https://uploads.example.com/large.bin

# Force the optimized receiver-aware protocol.
slipstream upload large.bin https://uploads.example.com/large.bin \
  --upload-protocol content-range --mode hybrid

# Use a trusted LAN peer as an upload relay too.
slipstream upload large.bin https://uploads.example.com/large.bin \
  --planner --peer http://192.168.1.42:8001

# Direct generic upload for a normal PUT endpoint or presigned URL.
slipstream upload large.bin "$PRESIGNED_PUT_URL" --upload-protocol single-put

# Forward target-specific headers. Helpers will see these if helper lanes are used.
slipstream upload large.bin https://uploads.example.com/large.bin \
  --upload-header 'Authorization: Bearer token'
```

For optimized uploads, the receiver must support `Content-Range` chunk assembly.
`slipstream-receiver` is the included compatible receiver.

## Always-on browser handoff

Run the local daemon:

```bash
slipstream-daemon
```

It listens on `127.0.0.1:8765` and accepts:

```bash
curl -X POST http://127.0.0.1:8765/downloads \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com/big-file.iso","mode":"auto"}'

curl -X POST http://127.0.0.1:8765/uploads \
  -H 'Content-Type: application/json' \
  -d '{"file":"/Users/me/large.bin","url":"https://uploads.example.com/large.bin","mode":"auto"}'
```

For Chromium/Brave, load `integrations/browser-extension` as an unpacked
extension. When its badge says `ON`, ordinary HTTP(S) browser downloads are
handed to the daemon, so the same adaptive Slipstream engine runs without
changing the website's download button. The extension posts to the daemon
first and only cancels the browser's native transfer after Slipstream accepts
the job; if the daemon is offline, the browser download continues normally.

Open `http://127.0.0.1:8765/ui` for the local dashboard. The dashboard exposes
downloads, uploads, progress-aware transfer history, LAN peer add/remove,
LAN discovery/pairing, and product models:

| Model | Behavior |
| ----- | -------- |
| Turbo Auto | Default browser/UI model; probes direct, helpers, and peers before the planner picks the lowest ETA plan. |
| Balanced Auto | Planner on, but skips helper discovery when direct is already fast enough for the file. |
| Latency First | Caps helper fanout and favors lower-startup plans. |
| Relay Fleet | Helper/peer lanes only, useful when direct is bad or throttled. |
| Hybrid Mesh | Forces direct plus helper/peer candidates for WAN experiments. |
| Direct Safe | Uses only the direct path with Slipstream resume safety. |

### Menubar app (macOS)

On macOS you can install the optional menubar agent:

```bash
pip install 'slipstream[agent]'
slipstream-daemon &
slipstream-agent
```

It polls the daemon every two seconds, shows active transfer count in the
menubar title, and surfaces recent transfers in a submenu. Click a finished
transfer to reveal it in Finder, use "New download…" or "Paste URL from
clipboard" to queue transfers, and toggle the v2 planner on or off from the
menu. Config lives at `~/.slipstream/agent.json`.

## Benchmarking

```bash
# One-liner
bench/bench.sh https://your-test-url

# Full control: multiple URLs, methods, trials, named output
python bench/benchmark.py \
    https://ftp.riken.jp/Linux/kernel.org/linux/kernel/v6.x/linux-6.1.tar.xz \
    --methods curl,aria2c,slipstream --trials 5 --out bench/out/run1

# Large real-world sanity check; quote the URL and keep flags as separate args.
SLIPSTREAM_DOWNLINK_CAP_MBPS=110 python bench/benchmark.py \
    "https://www.releases.ubuntu.com/24.04/ubuntu-24.04.4-live-server-amd64.iso" \
    --methods curl,slipstream --trials 2 --out bench/out/ubuntu-24.04
```

Emits a markdown report (`bench/out/run1.md`) with median/mean/min/max throughput, standard deviation, coefficient of variation, failure counts, speedup vs curl, wall-clock time saved, and integrity checks, plus JSON and CSV sidecars with raw trials.
Set `SLIPSTREAM_ARGS` to pass tuning flags through the benchmark harness, e.g. `SLIPSTREAM_ARGS="--chunk-size 64m"` or `SLIPSTREAM_ARGS="--probe-helpers --max-helpers 3"`. For home-link tests, set `SLIPSTREAM_DOWNLINK_CAP_MBPS` to your measured downlink so the planner does not assume helpers can exceed the physical local ceiling.

The most honest test uses a source with no CDN edge near you — CDN-fronted URLs mute the gap.

**See [docs/benchmark-playbook.md](docs/benchmark-playbook.md) for a full $0 playbook** covering Oracle Cloud signup, VM launch, firewall config, helper install, and report publication.

## Current limitations

- **Probes are TCP-slow-start-dominated on high-RTT links.** Tiny probes on ~500 ms RTT routes measure mostly TCP startup, not steady state. v2 uses a larger direct probe for large downloads, subtracts TTFB from probe Mbps, normalizes host priors such as `www.example.com` vs `example.com`, and falls back to direct when relay signals are only comparable instead of clearly stronger.
- **Loopback peers don't add bandwidth, only cache.** A peer at `127.0.0.1` shares your device's uplink with the direct lane, so they compete. v2 detects loopback endpoints and excludes them from hybrid plans — they remain useful for serving cached chunks on repeat transfers. For actual parallelism on a LAN, the peer needs to be on a different device.
- **Coordinator intelligence is file-backed.** It now ingests helper outcomes and helper health reports, applies ASN/region/trust/load/price policy, and returns ranked recommendations, but it is still a lightweight self-hosted control plane rather than a managed global service.
- **Browser hook is an unpacked extension.** Packaging/signing and Firefox/Safari variants are still future work.
- **Non-range servers fall back to direct-only.** Helpers require byte ranges because chunk writes must be offset-safe.
- **Optimized uploads require receiver support.** Generic one-shot upload URLs use direct single `PUT`; chunked upload requires a receiver that accepts `Content-Range`, such as the included `slipstream-receiver`.
- **Cache policy is conservative.** Helpers avoid private, no-store, cookie-setting, and query-string URLs by default.
- **Helper trust still matters.** Helpers see relayed bytes; LAN peer pairing uses the same `SLIPSTREAM_SECRET` mechanism as remote helpers when you set a secret. Resumable manifests and receipts can be HMAC-signed. For **TLS to remote helpers**, use HTTPS helper URLs and optionally `SLIPSTREAM_REQUIRE_HTTPS_HELPERS=1`. End-to-end payload encryption beyond TLS is not implemented.

## Roadmap

- [x] Smaller chunks + work-stealing queue (fault tolerance + load balancing)
- [x] Destination-specific helper probing and client-side selection
- [x] Chunk retry on a different helper
- [x] Direct path as a scheduler lane with auto-bypass
- [x] Resumable `.part` manifests with per-chunk SHA-256
- [x] Helper chunk cache for public validator-backed ranges
- [x] Local daemon plus Chromium/Brave download handoff
- [x] Adaptive upload mode with direct/helper/hybrid lanes
- [x] Slipstream-aware receiver for hashed resumable `Content-Range` uploads
- [x] **v2**: completion-time planner (direct / helper / peer / hybrid candidate scoring)
- [x] **v2**: LAN peer lane with two-leg (source→peer, peer→you) probing
- [x] **v2**: persistent priors per `(destination, lane)` with cache-aware updates
- [x] **v2**: live replanner that retires straggler lanes mid-transfer
- [x] **v2**: structured JSONL telemetry (`transfer.started`, `plan.selected`, `plan.replanned`, `transfer.completed`)
- [x] **v2**: loopback-peer detection + exclusion from hybrid plans
- [x] **v2**: UDP LAN peer discovery primitives + daemon pairing endpoint
- [x] **v2**: coordinator route-history outcome ingestion and helper re-ranking
- [x] **v2**: optional HMAC-signed resumable manifests (`SLIPSTREAM_MANIFEST_KEY`)
- [x] **v2**: optional signed final transfer receipts (`--receipt`)
- [x] **v2**: receiver-aware upload helper-to-target probes
- [x] **v2**: daemon job cancellation hook for agent/native UI
- [x] **v2**: multi-WAN parallel direct lanes (`SLIPSTREAM_BIND_ADDRESSES`)
- [x] **v2**: selective whole-file gzip heuristic (`SLIPSTREAM_WHOLEFILE_GZIP`, range downloads unchanged)
- [x] **v2**: mDNS (`_slipstream._tcp`) + UDP discovery merge; helper registration when `SLIPSTREAM_PEER_ADVERTISE=1`
- [x] **v2**: ASN/region/trust/load-aware helper recommendations from coordinator metadata, helper reports, and route history
- [x] **v2**: menubar “Discover Wi‑Fi helpers…”; `slipstream shell install` for Finder/Explorer-style shortcuts (pause/resume UI still basic)
- [ ] Signed end-to-end release manifests
- [ ] End-to-end encrypted helper relays (beyond TLS + `SLIPSTREAM_REQUIRE_HTTPS_HELPERS`)
- [ ] Packaged Brave/Firefox/Safari browser extensions
- [ ] Reciprocity protocol: users run helpers, earn credits toward pulls

## License

MIT. See [LICENSE](LICENSE).
