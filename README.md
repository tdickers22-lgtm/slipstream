# Slipstream

A download accelerator for the long internet.

Slipstream speeds up large downloads from distant servers by fanning out byte-range requests across helper nodes near the source. Each helper pulls one chunk at full speed (low RTT to the server) and streams it to you in parallel. Your downlink fills up; the long-distance bottleneck disappears.

The hard ceiling is your own downlink capacity — Slipstream cannot make data move faster than that. The win is converting a latency-bottlenecked single stream into a bandwidth-bottlenecked parallel one, which in practice is often 5–20x faster on long-haul downloads from non-CDN sources.

This repository is **v1**: a CLI client, a helper service, and a coordinator. Designed to run on ~$30/month of VPSes.

## Architecture

```
                          coordinator (returns list of helpers)
                               │
                               ▼
   client ────── GET /helpers ─┘
      │
      │ parallel ranged GETs:  helper/fetch?url=...&start=X&end=Y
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
```

- **Client** HEADs the source URL, asks the coordinator for helpers, splits the byte range evenly across them, and writes each chunk at its offset using `pwrite`.
- **Helper** is a thin streaming proxy: it accepts `?url=&start=&end=`, issues a `Range: bytes=start-end` request to the source, and streams bytes back.
- **Coordinator** returns the list of helpers. In v1 this is a static `helpers.json`. ASN-scored, RTT-aware selection is future work.

TLS terminates at the source server, so helpers only see ciphertext.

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

### 4. Point your client at it

```bash
export SLIPSTREAM_COORDINATOR=https://coordinator.yourdomain.com
export SLIPSTREAM_SECRET=paste-secret-here
slipstream https://example.com/big-file.iso
```

## Usage

```
slipstream <url> [-o OUTPUT] [-c COORDINATOR_URL] [-s SECRET]

  SLIPSTREAM_COORDINATOR   base URL of the coordinator
  SLIPSTREAM_SECRET        shared secret (Bearer token) for helper auth
```

Exit codes: `0` success, `2` precondition failed (no content-length, no helpers, source error).

## Benchmarking

```bash
# One-liner
bench/bench.sh https://your-test-url

# Full control: multiple URLs, methods, trials, named output
python bench/benchmark.py \
    https://ftp.riken.jp/Linux/kernel.org/linux/kernel/v6.x/linux-6.1.tar.xz \
    --methods curl,aria2c,slipstream --trials 5 --out bench/out/run1
```

Emits a markdown report (`bench/out/run1.md`) with median throughput, speedup vs curl, and integrity check, plus a JSON sidecar with the raw trials.

The most honest test uses a source with no CDN edge near you — CDN-fronted URLs mute the gap.

**See [docs/benchmark-playbook.md](docs/benchmark-playbook.md) for a full $0 playbook** covering Oracle Cloud signup, VM launch, firewall config, helper install, and report publication.

## Limitations (v1)

- **No mid-chunk fault tolerance.** If a helper dies partway, that chunk's bytes so far are lost. Next version will use smaller chunks + a work-stealing queue.
- **Static helper list.** The coordinator ignores the destination and returns all configured helpers. Next version: helpers advertise rolling RTT measurements to major ASNs; coordinator picks by destination ASN.
- **No graceful fallback for non-range servers.** Currently warns and tries anyway. Next version: fall back to a single helper acting as a plain relay.
- **No retries.** A transient HTTP error aborts the download. Low-hanging fruit.
- **TLS to source is verified by helper, not client.** The client trusts the helper's word that the bytes came from the source. Signed manifests would close this gap for verifiability.

## Roadmap

- [ ] Smaller chunks + work-stealing queue (fault tolerance + load balancing)
- [ ] ASN-scored helper selection (coordinator does the actual smart thing)
- [ ] Retries and graceful fallback
- [ ] Content-hash verification (end-to-end integrity)
- [ ] Brave/Firefox browser extension for one-click accelerated downloads
- [ ] Reciprocity protocol: users run helpers, earn credits toward pulls

## License

MIT. See [LICENSE](LICENSE).
