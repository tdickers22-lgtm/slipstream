# Slipstream

An adaptive transfer optimizer for the long internet.

Slipstream optimizes large object movement. For downloads, it probes the ordinary direct path and any configured helper paths, then fetches byte ranges through the fastest safe lanes. For uploads, it can use a direct single `PUT` for generic targets or a chunked, hashed, resumable `Content-Range` upload when the receiver is Slipstream-aware. In both directions, the goal is the same: choose the fastest safe communication lane for this file right now.

The hard ceiling is your own local link: downlink for downloads, uplink for uploads. The win is converting a latency-bottlenecked single stream into a bandwidth-bottlenecked parallel transfer when the direct path leaves capacity unused. In the current 3.4 GB RIKEN-to-Montreal benchmark, three helpers delivered 102.4 Mbps median download throughput versus 48.9 Mbps with `curl`, with matching SHA-256 output.

This repository includes a CLI client, a local daemon for browser/OS handoff, a helper service, a Slipstream-aware upload receiver, and a coordinator. Designed to run on a small fleet of VPS helpers.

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
- **Coordinator** returns the list of helpers. In v1 this is a static `helpers.json`. ASN-scored, RTT-aware selection is future work.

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

## Deployment (the $50 build)

Three helpers in strategic regions plus a tiny coordinator. Suggested starting footprint:

| Role          | Region           | Provider  | Approx. cost |
| ------------- | ---------------- | --------- | ------------ |
| Helper 1      | US East (Ashburn)| Hetzner   | $5 / month   |
| Helper 2      | EU (Falkenstein) | Hetzner   | $5 / month   |
| Helper 3      | Asia (Singapore) | Vultr     | $6 / month   |
| Coordinator   | any              | Hetzner   | $5 / month   |
| Receiver      | your storage side| any       | optional     |
|               |                  | **Total** | **~$21/mo**  |

One-time domain or subdomain setup: ~$10/year.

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

# Force a strategy when benchmarking or debugging.
slipstream "$URL" --mode direct
slipstream "$URL" --mode hybrid
slipstream "$URL" --mode helpers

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
canceled and handed to the daemon, so the same adaptive Slipstream engine runs
without changing the website's download button.

## Benchmarking

```bash
# One-liner
bench/bench.sh https://your-test-url

# Full control: multiple URLs, methods, trials, named output
python bench/benchmark.py \
    https://ftp.riken.jp/Linux/kernel.org/linux/kernel/v6.x/linux-6.1.tar.xz \
    --methods curl,aria2c,slipstream --trials 5 --out bench/out/run1
```

Emits a markdown report (`bench/out/run1.md`) with median/mean/min/max throughput, standard deviation, coefficient of variation, failure counts, speedup vs curl, wall-clock time saved, and integrity checks, plus JSON and CSV sidecars with raw trials.
Set `SLIPSTREAM_ARGS` to pass tuning flags through the benchmark harness, e.g. `SLIPSTREAM_ARGS="--chunk-size 64m"` or `SLIPSTREAM_ARGS="--probe-helpers --max-helpers 3"`.

The most honest test uses a source with no CDN edge near you — CDN-fronted URLs mute the gap.

**See [docs/benchmark-playbook.md](docs/benchmark-playbook.md) for a full $0 playbook** covering Oracle Cloud signup, VM launch, firewall config, helper install, and report publication.

## Limitations (v1)

- **No global helper intelligence.** The coordinator still returns a static helper list; the client does active per-transfer probing and selection. Long-lived ASN/RTT telemetry is future work.
- **Browser hook is an unpacked extension.** It gives the daemon a real click-to-Slipstream path, but packaging/signing and Firefox/Safari variants are still future work.
- **Non-range servers use direct-only fallback.** Helpers require byte ranges because chunk writes must be offset-safe.
- **Optimized uploads require receiver support.** Generic one-shot upload URLs use direct single `PUT`; helper/hybrid upload optimization requires a receiver that accepts `Content-Range` chunks, such as `slipstream-receiver`.
- **Probe overhead.** Destination-specific helper scoring downloads a small byte range through each helper before the real transfer. This is worth it for large files, but not for tiny files.
- **Cache policy is conservative.** Helpers avoid private, no-store, cookie-setting, and query-string URLs by default, so some repeat downloads will not cache unless explicitly configured.
- **Helper trust still matters.** The client trusts helpers for relayed bytes and helpers can see upload bytes routed through them. Signed manifests and encrypted helper relays would close more of this gap.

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
- [ ] ASN-scored helper selection (coordinator does the actual smart thing)
- [ ] Signed end-to-end manifests
- [ ] End-to-end encrypted helper relays
- [ ] Packaged Brave/Firefox/Safari browser extensions
- [ ] Reciprocity protocol: users run helpers, earn credits toward pulls

## License

MIT. See [LICENSE](LICENSE).
