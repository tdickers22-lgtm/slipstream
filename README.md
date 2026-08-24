# Slipstream

An adaptive transfer optimizer for the long internet.

Slipstream optimizes large object movement. For downloads, it probes the ordinary direct path and any configured helper paths, then fetches byte ranges through the fastest safe lanes. For uploads, it can use a direct single `PUT` for generic targets or a chunked, hashed, resumable `Content-Range` upload when the receiver is Slipstream-aware. In both directions, the goal is the same: choose the fastest safe communication lane for this file right now.

The hard ceiling is your own local link: downlink for downloads, uplink for uploads. The win is converting a latency-bottlenecked single stream into a bandwidth-bottlenecked parallel transfer when the direct path leaves capacity unused — specifically, when your direct path to a source is long-haul and one of your helpers is geographically closer to it.

This repository includes a CLI client, a local daemon for browser/OS handoff, a helper service, a Slipstream-aware upload receiver, and a coordinator. It works locally, across trusted LAN devices, or with helpers you operate behind authenticated TLS endpoints.

## What ships in v0.3.0

Release 0.3.0 uses the v2 completion-time planner by default for CLI, upload, and daemon jobs. Use `--no-planner` or `SLIPSTREAM_PLANNER=0` only for legacy A/B tests.

- **Completion-time planner.** Builds candidate plans (direct-only, each helper solo, hybrid mixes) and picks the one that minimizes estimated wall-clock time, not raw Mbps. Horizon-aware: tiny / medium / large files get different exploration budgets.
- **LAN peer mode.** A peer is just a `slipstream-helper` running on another device in your LAN. The client discovers it via `--peer URL` (or `SLIPSTREAM_PEERS`, or `~/.slipstream/peers.json`), probes both legs (source→peer, peer→you), and treats it as a `LOCAL_PEER` lane. Loopback peers (`127.0.0.1`) are auto-detected and kept out of hybrid plans, since they share the target's uplink and can't add bandwidth.
- **Persistent priors.** `~/.slipstream/priors.json` EMAs post-transfer throughput per `(destination host, lane)` so the planner stops from zero less often. Cache-hit bytes are excluded from prior updates so peer caches don't inflate their apparent throughput.
- **Live replanner.** While a transfer runs, watches per-lane chunk throughput and retires lanes whose real rate is far below the fastest lane. Prevents stragglers on small/noisy helpers.
- **Structured telemetry.** `--telemetry-file` (or `SLIPSTREAM_TELEMETRY_FILE`) writes JSONL events: `transfer.started`, `plan.selected` (with the top alternatives and expected times), `plan.replanned`, `transfer.completed`. Replayable for offline analysis.
- **Coordinator control-plane priors.** The coordinator can rank helpers by metadata, ASN/region hints, route outcomes, helper health reports, load, trust, and price policy. The local planner still makes the final decision after probing.
- **Cache-aware helper lanes.** Helper probes ask `/cache` for the first probe range, label cache-hot helpers as cache-assisted lanes, and keep cache-hit bytes out of future origin-throughput priors.
- **Malleable infrastructure.** Every combination of `{coordinator absent, helpers.json empty, dead helper entries, 0 peers, N peers}` works. Missing pieces degrade gracefully instead of failing.
- **Integrity-first ranges.** Exact `Content-Range` and source validators are checked before a chunk is written. `--sha256` adds an expected whole-file digest and discards output on mismatch.
- **Authoritative resumable uploads.** Manifest v2 negotiates `content-range-v1` with the receiver, uses a server-issued upload session, reconciles server ranges on resume, and verifies the assembled whole-file SHA-256 before final rename.
- **Secure local handoff.** The daemon is loopback-only, bearer-token authenticated, output-confined, and backed by durable job/reservation state. Browser handoff reserves first and commits only after native cancellation succeeds.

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
                  │  source  │         (safe HTTP range source)
                  └──────────┘

   sender ─────── upload scheduler ─────── receiver
      │          direct Content-Range PUT      ▲
      └──────── helper/upload relay lanes ─────┘
```

- **Client** probes the source and candidate paths, chooses `auto`, `direct`, `hybrid`, or `helpers` lanes, and lets safe lanes pull chunks from a shared queue. Finished chunks are written at their offset and recorded in a structurally validated manifest v2.
- **Upload client** uses a direct single `PUT` for generic targets. For receivers that explicitly advertise `content-range-v1`, it opens a server-authoritative upload session, sends hashed chunks over direct/helper lanes, reconciles server ranges, and verifies final server status and digest.
- **Local daemon** exposes token-authenticated `POST /downloads` and `POST /uploads` on `127.0.0.1:8765` so integrations can hand normal transfers to Slipstream while it is running.
- **Helper** is a streaming proxy with an optional chunk cache: `/probe` times a small ranged fetch from the source, `/fetch?url=&start=&end=` serves a cached public chunk or issues `Range: bytes=start-end`, `/upload-probe` measures client-to-helper upload capacity, `/upload` relays chunked upload PUTs, and `/cache` reports cache hits.
- **Receiver** accepts whole-file PUTs and authenticated Slipstream upload sessions, bounds file/chunk sizes, validates chunk and whole-file hashes, and finalizes with an atomic rename.
- **Coordinator** returns ranked helper recommendations from `helpers.json` plus optional metadata, route outcomes, helper reports, ASN/region hints, trust filters, and price policy. The client still probes and owns the final lane choice.
- **Planner (v2)** runs client-side. Given probe results + persisted priors, enumerates candidate plans, scores each for expected completion time, picks the minimum, and emits telemetry. Excludes loopback peers from hybrid plans and drops relays whose measured throughput is dramatically below direct.

Helpers fetch source URLs and relay upload bytes themselves, so they can see requested public download bytes and any upload bytes routed through them. Use helpers you operate or trust. Coordinator-provided remote helpers must use HTTPS by default; HTTP is limited to the same host as an explicitly HTTP coordinator for local-stack development. Explicitly paired LAN peers may still use HTTP. A helper rejects loopback, private, link-local, metadata, and unsafe redirect targets by default; do not enable `SLIPSTREAM_ALLOW_PRIVATE_TARGETS=1` on an Internet-facing helper.

## Quickstart

```bash
git clone https://github.com/tdickers22-lgtm/slipstream
cd slipstream
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[lan,relay]'

slipstream --version
slipstream --help

# Runs a disposable range origin, helper, coordinator, and real download.
./scripts/run_local_stack_test.sh auto

# Try receiver-aware uploads locally.
SLIPSTREAM_RECEIVER_DIR=/tmp/slipstream-receiver slipstream-receiver &
RECEIVER_PID=$!
for _ in {1..50}; do
  curl --fail --silent http://127.0.0.1:8770/health >/dev/null && break
  sleep 0.1
done
curl --fail --silent http://127.0.0.1:8770/health >/dev/null
printf 'hello slipstream\n' > sample.txt
slipstream upload sample.txt http://localhost:8770/sample.txt --mode direct
cmp sample.txt /tmp/slipstream-receiver/sample.txt
kill "$RECEIVER_PID"
```

The Python distribution name is `slipstream-transfer` (the import package and
commands remain `slipstream`). Until the `v0.3.0` release is actually
published, install from a reviewed checkout as above. After publication, the
equivalent pinned install is
`python -m pip install 'slipstream-transfer[lan,relay]==0.3.0'`.

The local harness proves behavior, not a speedup. A relay only helps when its path to the origin is materially better than the client's direct path.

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

Choose infrastructure by topology, trust, and current provider pricing. Do not assume that more helpers are better: start with one region near the origins you use, measure it, then add another only if it improves a real route.

### Option A — Fly.io Machine

The included `fly.toml` has no app name or fixed region. It uses an on-demand `shared-cpu-1x` Machine by default; the first request after an idle stop can be slower. Set `auto_stop_machines = 'off'` and keep one Machine running only when warm probes matter more than idle cost.

```bash
APP="your-unique-slipstream-helper"
REGION="iad"  # choose with: fly platform regions
SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"

fly launch --name "$APP" --region "$REGION" --copy-config --no-deploy
fly secrets set --app "$APP" SLIPSTREAM_SECRET="$SECRET"
fly deploy --app "$APP"
curl --fail "https://${APP}.fly.dev/health"
```

Fly.io has no general free tier for new accounts; compute and outbound transfer are usage-billed. Check the [current pricing](https://fly.io/docs/about/pricing/) and [cost-management guidance](https://fly.io/docs/about/cost-management/) before deploying a relay, because transfer volume can dominate its cost. Secrets belong in `fly secrets`, not `fly.toml` ([Fly secrets documentation](https://fly.io/docs/apps/secrets/)).

To add a second region, create another helper app with its own URL. Coordinator-provided helpers currently share the client's one `SLIPSTREAM_SECRET`, so use the same strong fleet secret (or register independently credentialed helpers as peers). Keeping each region as an explicit app makes placement and cost visible; listing a region does not by itself create the topology you intend.

### Option B — VPSes you operate

Use the provider and regions that fit your measured routes. Prices, egress allowances, and stock change often, so this repository does not claim a fixed monthly fleet price. The hardened scripts below install a pinned release or commit, run each service without root privileges, bind it to loopback, and expect an HTTPS reverse proxy on the same host.

### Option C — Zero remote helpers, trusted LAN peers

Slipstream is still useful as a resumable-download CLI with LAN peer support even without any remote helpers. Install it on two or more devices on your network and use `--peer http://<lan-ip>:8001` to turn any idle device into a relay. Useful when the target device is on weak Wi-Fi but you have another machine on Ethernet.

See [LAN helpers on the same Wi‑Fi](#lan-helpers-on-the-same-wi-fi-operator) for advertise/discover flows, mDNS, and pairing.

---

## LAN helpers on the same Wi‑Fi (operator)

Goal: another laptop or desktop on your LAN runs `slipstream-helper`; your download machine finds it without hand-typing IPs, then you approve it once so it stays trusted.

### On the helper machine (the “stronger” box)

1. Install Slipstream and optional mDNS (recommended so peers show up without relying only on UDP broadcast):

   ```bash
   # From the repository root before v0.3.0 is published:
   python -m pip install -e '.[lan,relay]'
   # After publication:
   # python -m pip install 'slipstream-transfer[lan,relay]==0.3.0'
   ```

2. Run the helper bound to your LAN address (not only `127.0.0.1`), with advertisement enabled:

   ```bash
   export SLIPSTREAM_PEER_ADVERTISE=1          # UDP broadcast on port 8787 (default)
   export SLIPSTREAM_PEER_MDNS=1               # default; set to 0 to disable mDNS registration
   export HOST=0.0.0.0                        # explicit non-loopback bind
   export SLIPSTREAM_HELPER_HOST=192.168.1.42 # advertised LAN address
   export PORT=8001
   export SLIPSTREAM_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
   slipstream-helper
   ```

   Optional: set `SLIPSTREAM_HELPER_PUBLIC_URL=http://192.168.1.42:8001` if the auto-detected URL is wrong.

   A non-loopback helper refuses to start without `SLIPSTREAM_SECRET` unless you deliberately set the unsafe `SLIPSTREAM_INSECURE_PUBLIC=1` escape hatch.

3. Pairing verifies the secret against authenticated `GET /auth-check`, then reads the public, sanitized health response. Use the same `SLIPSTREAM_SECRET` on the client.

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
| `SLIPSTREAM_ALLOW_INSECURE_PUBLIC_HELPERS` | Unsafe override that permits coordinator-provided public `http://` helpers. Public helpers require HTTPS by default. |
| `SLIPSTREAM_REQUIRE_HTTPS_HELPERS` | Legacy strict policy: reject every `http://` helper, including loopback/private-LAN endpoints. |
| `SLIPSTREAM_BIND_ADDRESSES` | Comma-separated local IPs — one **parallel direct lane** per address (multi‑WAN / multi‑NIC). When set, unbound direct probes are skipped for that run. |
| `SLIPSTREAM_DOWNLINK_CAP_MBPS` | Optional download cap for planner scoring. Set this to your measured downlink, e.g. `110`, when benchmarking on a known home link. |
| `SLIPSTREAM_UPLINK_CAP_MBPS` | Optional upload cap for planner scoring. |
| `SLIPSTREAM_WHOLEFILE_GZIP` | `auto` / `on` / `off` — selective gzip for **whole-file** direct downloads only (sources without byte ranges). |
| `SLIPSTREAM_COMPRESS_THRESHOLD` | `0.0`–`1.0` compressibility bar for `auto` whole-file gzip (default `0.12`). |
| `SLIPSTREAM_HELPER_SEND_UPSTREAM_HINT` | `1`: helper adds `X-Slipstream-Helper: 1` on upstream Range GETs for private origins or the asymmetric local demo. |
| `HOST` | Bind address for helper, coordinator, or receiver. The secure default is `127.0.0.1`; a public bind requires that service's credential. |
| `SLIPSTREAM_COORDINATOR_TOKEN` | Bearer token for coordinator mutation APIs and client outcome reports. Required when the coordinator binds publicly. |
| `SLIPSTREAM_RELAY_CRYPTO` | Client policy: `off` (default), `preferred` (allow plaintext fallback), or `required`/truthy (fail closed). |

### Finder / Explorer / desktop shortcuts

Generate helper scripts and platform-specific setup steps:

```bash
slipstream shell install
slipstream shell paths
```

On macOS this prints an Automator **Quick Action** recipe that runs the installed shell script against URLs (same daemon as the browser extension).

---

For remote helpers, keep the data plane authenticated even when the coordinator's read-only list is public. For LAN-only use, you can skip the remote coordinator/VPS sections.

The client rejects coordinator-provided public `http://` helpers by default.
Use HTTPS remotely. `SLIPSTREAM_ALLOW_INSECURE_PUBLIC_HELPERS=1` is a deliberate
unsafe compatibility override; `SLIPSTREAM_REQUIRE_HTTPS_HELPERS=1` is stricter
and rejects all HTTP helpers, including loopback/private-LAN endpoints.

### 1. Generate separate service credentials

```bash
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
```

Generate and retain a different token for the helper, coordinator, and receiver. Helpers and their clients share `SLIPSTREAM_SECRET`; coordinator mutation clients use `SLIPSTREAM_COORDINATOR_TOKEN`; receiver clients send `SLIPSTREAM_RECEIVER_SECRET` as the target's bearer token. Separation limits the impact of one leaked credential.

### 2. Provision each helper VPS

On each helper VPS (fresh Ubuntu/Debian), run from a trusted checkout. The installer requires `SLIPSTREAM_REF`; use the full reviewed post-audit commit SHA now, or a published release tag after one exists. It intentionally has no mutable default.

```bash
sudo -E env SLIPSTREAM_SECRET="paste-secret-here" \
    SLIPSTREAM_REF="full-reviewed-commit-sha" \
    bash deploy/setup-helper.sh
```

The script validates inputs, checks out the selected ref in detached mode, installs the relay crypto extra into a private venv, creates a non-login service user, generates an X25519 helper key when needed, and installs a sandboxed systemd unit. It listens only on `127.0.0.1:8001`.

After the release tag is published, `SLIPSTREAM_REF=v0.3.0` is the readable
equivalent. `SLIPSTREAM_REF=main` is permitted only as an explicit
development choice; it is mutable and is not a production pin.

Put it behind a reverse proxy with TLS (Caddy is the lowest-friction option):

```caddyfile
# /etc/caddy/Caddyfile
helper-us-east.yourdomain.com {
    reverse_proxy localhost:8001
}
```

Caddy auto-provisions Let's Encrypt certs.

Expose only ports `22`, `80`, and `443` in the cloud firewall. Do not expose port `8001`; Caddy reaches it over loopback. Confirm both authentication and SSRF policy before adding the URL to a client:

```bash
curl --fail https://helper-us-east.yourdomain.com/health
curl --fail \
  -H "Authorization: Bearer $SLIPSTREAM_SECRET" \
  https://helper-us-east.yourdomain.com/auth-check
```

The helper accepts only public HTTP(S) targets by default and revalidates redirects. `SLIPSTREAM_ALLOW_PRIVATE_TARGETS=1` permits private/loopback targets and therefore belongs only on an isolated, trusted LAN helper.

Helper caching has a 10 GB default limit. The systemd installer places it at
`/var/cache/slipstream-helper`; ad-hoc processes default to
`/tmp/slipstream-cache`. Tune the installed helper in
`/etc/slipstream/helper.env`, then restart it:

```ini
SLIPSTREAM_CACHE_DIR=/var/cache/slipstream-helper
SLIPSTREAM_CACHE_MAX_BYTES=53687091200
```

```bash
sudo systemctl restart slipstream-helper
```

Helpers cache range chunks only when the response has an `ETag` or
`Last-Modified`, or is explicitly `immutable`. Unvalidated `public` responses
remain uncached unless `SLIPSTREAM_CACHE_UNVALIDATED_PUBLIC=1` is deliberately
enabled. Query-string URLs are excluded unless
`SLIPSTREAM_CACHE_SIGNED_URLS=1` is set.

### 3. Provision the coordinator VPS

```bash
sudo -E env \
  SLIPSTREAM_COORDINATOR_TOKEN="paste-a-different-token-here" \
  SLIPSTREAM_REF="full-reviewed-commit-sha" \
  bash deploy/setup-coordinator.sh
```

Edit `/etc/slipstream/helpers.json` with your helper URLs:

```json
[
    "https://helper-us-east.yourdomain.com",
    "https://helper-eu.yourdomain.com",
    "https://helper-sg.yourdomain.com"
]
```

Validate the JSON, then restart:

```bash
python3 -m json.tool /etc/slipstream/helpers.json >/dev/null
sudo systemctl restart slipstream-coordinator
```

Put its loopback address behind Caddy too, on e.g. `coordinator.yourdomain.com`. `GET /helpers` stays readable so clients can discover lanes; outcome, report, and billing mutations require the coordinator token when configured. A public bind refuses to start without that token unless the explicit unsafe override is set.

### 4. Optional Slipstream-aware receiver

Run `slipstream-receiver` anywhere you want optimized uploads to land:

```bash
export SLIPSTREAM_RECEIVER_DIR=/srv/slipstream-uploads
export SLIPSTREAM_RECEIVER_SECRET="paste-a-third-token-here"
HOST=127.0.0.1 PORT=8770 slipstream-receiver
```

Put it behind TLS with Caddy:

```caddyfile
uploads.yourdomain.com {
    reverse_proxy localhost:8770
}
```

The receiver advertises `Slipstream-Upload: content-range-v1`. The client first creates or inspects a server-issued upload session, then includes its ID and the whole-file digest with every hashed chunk. Resume state is reconciled against server ranges, and the receiver verifies the assembled SHA-256 before atomically publishing the final file. Default limits are 100 GiB per file, 256 MiB per chunk, and 4 MiB per probe; tune `SLIPSTREAM_RECEIVER_MAX_FILE_BYTES`, `SLIPSTREAM_RECEIVER_MAX_CHUNK_BYTES`, and `SLIPSTREAM_RECEIVER_MAX_PROBE_BYTES` deliberately.

### 5. Point your client at it

```bash
export SLIPSTREAM_COORDINATOR=https://coordinator.yourdomain.com
export SLIPSTREAM_SECRET=paste-helper-secret-here
export SLIPSTREAM_COORDINATOR_TOKEN=paste-coordinator-token-here
export SLIPSTREAM_RECEIVER_SECRET=paste-receiver-token-here

EXPECTED_SHA256="digest-from-the-artifact-publisher"
slipstream download https://example.com/big-file.iso \
  --sha256 "$EXPECTED_SHA256"

slipstream upload large.bin https://uploads.yourdomain.com/large.bin \
  --upload-header "Authorization: Bearer $SLIPSTREAM_RECEIVER_SECRET"
```

Never put a signed source URL, target credential, daemon token, or helper secret into shell history you do not control. Slipstream redacts these from its structured telemetry and normal job payloads, but your shell and reverse-proxy logs remain your responsibility.

## Usage

```
slipstream [download] <url> [-o OUTPUT] [-c COORDINATOR_URL] [-s SECRET] [options]

  SLIPSTREAM_COORDINATOR   base URL of the coordinator
  SLIPSTREAM_SECRET        shared secret (Bearer token) for helper auth
```

Useful options:

```bash
# Default: probe and choose direct, helper, or hybrid lanes automatically.
slipstream "$URL"

# Balanced Auto is the default. Turbo probes all eligible lanes.
slipstream "$URL" --product-model balanced
slipstream "$URL" --product-model turbo
slipstream "$URL" --product-model direct

# Require a digest obtained independently from the artifact publisher.
slipstream "$URL" --sha256 "$EXPECTED_SHA256"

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

# Manifest v2 resumes validated chunks through OUTPUT.part.manifest.json.
# State from older manifest versions is intentionally discarded.
slipstream "$URL" --no-resume
```

Exit codes: `0` success; `1` a transfer, integrity, or finalization failure;
`2` invalid input or an unmet precondition such as no usable requested lane;
`130` user interruption.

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

For optimized uploads, the target must explicitly return
`Slipstream-Upload: content-range-v1` to a successful `OPTIONS` request.
Slipstream never infers safe chunk assembly from generic `Accept-Ranges`.
`slipstream-receiver` is the included compatible receiver and requires a
server-issued upload session before the first chunk.

### Relay encryption policy

HTTPS protects client-to-helper transport and should always be used for remote
helpers. The optional `relay` extra also supports authenticated X25519 +
AES-256-GCM framing for `/fetch` bodies:

```bash
# From a reviewed checkout. After publication, install
# 'slipstream-transfer[relay]==0.3.0' instead.
python -m pip install -e '.[relay]'

# Client: fail instead of using a helper that cannot negotiate crypto v2.
export SLIPSTREAM_RELAY_CRYPTO=required
slipstream "$URL"
```

`SLIPSTREAM_RELAY_CRYPTO=off` is the default. `preferred` permits a plaintext
fallback and must be selected explicitly. `required`, `1`, `true`, and `on`
all fail closed when the dependency, helper key, advertised protocol, or frame
authentication is unavailable. The helper setup script generates and stores
`SLIPSTREAM_RELAY_X25519_PRIVATE_KEY`; for a manual helper, generate a raw
32-byte base64 key with:

```bash
python3 -c 'import base64,secrets; print(base64.b64encode(secrets.token_bytes(32)).decode())'
```

This protects the client/helper hop in addition to TLS; the helper still sees
origin plaintext and is not a blind end-to-end relay.

## Always-on browser handoff

Run the local daemon:

```bash
slipstream-daemon
```

It listens on `127.0.0.1:8765` and creates a mode-`0600` bearer token at
`~/.slipstream/daemon.token`. Python clients discover this token automatically.
For `curl`, load it explicitly:

```bash
TOKEN="$(cat ~/.slipstream/daemon.token)"

curl -X POST http://127.0.0.1:8765/downloads \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com/big-file.iso","mode":"auto","product_model":"balanced"}'

curl -X POST http://127.0.0.1:8765/uploads \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"file":"/Users/me/large.bin","url":"https://uploads.example.com/large.bin","mode":"auto"}'
```

Set `SLIPSTREAM_DAEMON_TOKEN` to provide a token through a secret manager, or
`SLIPSTREAM_DAEMON_TOKEN_FILE` to choose another token path. Download outputs
are confined to `SLIPSTREAM_DOWNLOAD_DIR` by default; the explicit
`SLIPSTREAM_ALLOW_ARBITRARY_OUTPUTS=1` escape hatch is intended only for trusted
single-user setups. Sanitized job history is journaled to
`~/.slipstream/daemon-jobs.sqlite3`; override it with `SLIPSTREAM_DAEMON_DB`.
Completed history is retained for 30 days and capped at 500 jobs by default;
adjust those bounds with `SLIPSTREAM_DAEMON_JOB_RETENTION_DAYS` and
`SLIPSTREAM_DAEMON_MAX_JOBS`. Interrupted running jobs are recovered through
their transfer manifests after restart. Browser reservations also survive a
restart until their short TTL expires; a reservation is committed only after
native cancellation succeeds. API download requests may include
`expected_sha256` with a trusted 64-character digest.

For Chromium/Brave, load `integrations/browser-extension` as an unpacked
extension. The hook is off by default. When its badge says `ON`, ordinary
HTTP(S) browser downloads are
handed to the daemon, so the same adaptive Slipstream engine runs without
changing the website's download button. The extension preflights and reserves
the output, asks the browser to cancel its native transfer, and only then
commits the Slipstream job. Preflight, reservation, and native-cancellation
failures leave the browser transfer alone. The extension monitors committed
jobs and shows a notification if one fails.
Copy the daemon token from `~/.slipstream/daemon.token` into the extension popup
before enabling the hook.

Open `http://127.0.0.1:8765/ui` for the local dashboard and paste the daemon
token when prompted. The dashboard exposes
downloads, uploads, progress-aware transfer history, LAN peer add/remove,
LAN discovery/pairing, and product models:

| Model | Behavior |
| ----- | -------- |
| Turbo Auto | Probes direct, helpers, and peers before the planner picks the lowest ETA plan. |
| Balanced Auto | Default browser/UI model; skips helper discovery when direct is already fast enough for the file. |
| Latency First | Caps helper fanout at two while the planner chooses lanes. |
| Relay Fleet | Helper/peer lanes only, useful when direct is bad or throttled. |
| Hybrid Mesh | Probes direct and relay candidates for WAN experiments; the planner may choose any safe subset. |
| Direct Safe | Uses only the direct path with Slipstream resume safety. |

### Menubar app (macOS)

On macOS you can install the optional menubar agent:

```bash
# From a reviewed checkout. After publication, install
# 'slipstream-transfer[agent]==0.3.0' instead.
python -m pip install -e '.[agent]'
slipstream-daemon &
slipstream-agent
```

The agent reads the same daemon token file automatically.

It polls the daemon every two seconds, shows active transfer count in the
menubar title, and surfaces recent transfers in a submenu. Click a finished
transfer to reveal it in Finder, use "New download…" or "Paste URL from
clipboard" to queue transfers, and toggle the v2 planner on or off from the
menu. Config lives at `~/.slipstream/agent.json`.

## Benchmarking

```bash
# One-liner
bench/bench.sh https://your-test-url

# Full control: use a current immutable URL you qualified first.
SLIPSTREAM_DOWNLINK_CAP_MBPS=110 python bench/benchmark.py "$URL" \
    --methods curl,aria2c,slipstream --trials 5 --out bench/out/run1
```

Emits a markdown report (`bench/out/run1.md`) with median/mean/min/max throughput, standard deviation, coefficient of variation, failure counts, speedup vs curl, wall-clock time saved, and integrity checks, plus JSON and CSV sidecars with raw trials.
Set `SLIPSTREAM_ARGS` to pass tuning flags through the benchmark harness, e.g. `SLIPSTREAM_ARGS="--chunk-size 64m"` or `SLIPSTREAM_ARGS="--probe-helpers --max-helpers 3"`. For home-link tests, set `SLIPSTREAM_DOWNLINK_CAP_MBPS` to your measured downlink so the planner does not assume helpers can exceed the physical local ceiling.

The most honest test uses a source with no CDN edge near you — CDN-fronted URLs mute the gap.

See [docs/benchmark-playbook.md](docs/benchmark-playbook.md) for a reproducible, cost-aware playbook covering topology, secure helper installation, cache controls, integrity, and honest report publication.

## Current limitations

- **Probes are TCP-slow-start-dominated on high-RTT links.** Tiny probes on ~500 ms RTT routes measure mostly TCP startup, not steady state. v2 uses a larger direct probe for large downloads, subtracts TTFB from probe Mbps, normalizes host priors such as `www.example.com` vs `example.com`, and falls back to direct when relay signals are only comparable instead of clearly stronger.
- **Loopback peers don't add bandwidth, only cache.** A peer at `127.0.0.1` shares your device's uplink with the direct lane, so they compete. v2 detects loopback endpoints and excludes them from hybrid plans — they remain useful for serving cached chunks on repeat transfers. For actual parallelism on a LAN, the peer needs to be on a different device.
- **Coordinator intelligence is file-backed.** It now ingests helper outcomes and helper health reports, applies ASN/region/trust/load/price policy, and returns ranked recommendations, but it is still a lightweight self-hosted control plane rather than a managed global service.
- **Browser hook is an unpacked extension.** Packaging/signing and Firefox/Safari variants are still future work.
- **Non-range servers fall back to direct-only.** Helpers require byte ranges because chunk writes must be offset-safe.
- **Optimized uploads require explicit receiver support.** Generic one-shot upload URLs use direct single `PUT`; chunked upload requires `content-range-v1` plus a server upload session, such as the included `slipstream-receiver`.
- **Cache policy is conservative.** Helpers avoid private, no-store, cookie-setting, and query-string URLs by default.
- **Helper trust still matters.** Helpers see origin and relayed plaintext; LAN peer pairing authenticates against `/auth-check` and stores its credential in a mode-`0600` file. Resumable manifests and receipts can be HMAC-signed. Remote coordinator helpers require HTTPS by default; same-host local development and explicitly paired LAN peers may use HTTP. Relay crypto v2 adds authenticated client/helper body encryption, but it does not make the helper blind.

## Roadmap

- [x] Smaller chunks + work-stealing queue (fault tolerance + load balancing)
- [x] Destination-specific helper probing and client-side selection
- [x] Chunk retry on a different helper
- [x] Direct path as a scheduler lane with auto-bypass
- [x] Structurally validated manifest v2 with per-chunk SHA-256 and cross-process transfer leases
- [x] Helper chunk cache for public validator-backed ranges
- [x] Local daemon plus Chromium/Brave download handoff
- [x] Adaptive upload mode with direct/helper/hybrid lanes
- [x] Slipstream-aware `content-range-v1` receiver with authoritative sessions and whole-file SHA-256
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
- [x] **v2**: token-authenticated daemon with durable job/reservation recovery and transactional browser handoff
- [x] **v2**: optional authenticated relay crypto v2 framing with fail-closed policy
- [x] **v2**: multi-WAN parallel direct lanes (`SLIPSTREAM_BIND_ADDRESSES`)
- [x] **v2**: selective whole-file gzip heuristic (`SLIPSTREAM_WHOLEFILE_GZIP`, range downloads unchanged)
- [x] **v2**: mDNS (`_slipstream._tcp`) + UDP discovery merge; helper registration when `SLIPSTREAM_PEER_ADVERTISE=1`
- [x] **v2**: ASN/region/trust/load-aware helper recommendations from coordinator metadata, helper reports, and route history
- [x] **v2**: menubar “Discover Wi‑Fi helpers…”; `slipstream shell install` for Finder/Explorer-style shortcuts (pause/resume UI still basic)
- [ ] Signed end-to-end release manifests
- [ ] Blind origin-to-client encryption in which the helper cannot see payload bytes
- [ ] Packaged Brave/Firefox/Safari browser extensions
- [ ] Reciprocity protocol: users run helpers, earn credits toward pulls

## License

MIT. See [LICENSE](LICENSE).
