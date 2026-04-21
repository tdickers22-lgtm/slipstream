# Benchmark Playbook

End-to-end recipe to produce a Slipstream benchmark report that's good enough to post publicly.

**Goal:** download a file through a geographically-distant helper and show slipstream beats plain `curl` on the same URL from the same client.

**Total cost:** $0 (Oracle Cloud Always Free + a few hours of your time).

---

## Step 0: What "a good benchmark" requires

The benchmark is only convincing if the helper is **near the source** and **far from you**. If the helper is next to you, you're just proving that a proxy doesn't help (it doesn't). If the helper is next to the source, you're proving that a short-RTT fetch-and-relay beats a long-RTT direct connection.

**Pick two corners of the world:**

| If you live in... | Put helper in... | Pick source URL hosted in... |
| --- | --- | --- |
| North America (east) | Tokyo or Sydney | Japan / Australia mirrors |
| North America (west) | Frankfurt or São Paulo | EU / SA mirrors |
| Europe | Singapore or Sydney | APAC mirrors |
| Australia | US East (Virginia) or Frankfurt | US / EU mirrors |

Source ≠ on a CDN. If the URL ends up served from a Cloudflare/Akamai edge near you, slipstream has nothing to improve. Use:
- University mirrors (e.g., `ftp.riken.jp`, `ftp.heanet.ie`, `mirror.internode.on.net`)
- Kernel.org regional mirrors (`cdn.kernel.org` is CDN'd — avoid; use `ftp.riken.jp/Linux/kernel.org/…`)
- Hugging Face model weights (large, mostly not CDN-fronted for older models)

---

## Step 1: Sign up for Oracle Cloud (15 minutes)

1. Go to **https://www.oracle.com/cloud/free/** and click **Start for free**.
2. Create account. You'll need:
    - A credit card (for identity verification only — not charged unless you upgrade)
    - A phone number
    - An email address
3. **Pick your home region carefully.** The region you pick at signup determines where your Always Free resources live and **cannot be changed later**. Pick a region far from your location. For a Montreal user, pick `ap-tokyo-1` or `ap-sydney-1`.
4. Complete signup, verify email/phone, wait ~5 minutes for tenancy provisioning.

If the signup flow fails (Oracle's signup is famously flaky): try a different browser, different card, or wait 30 minutes and retry. Do not rage-quit — the end result is worth the friction.

---

## Step 2: Launch a free ARM VM (10 minutes)

In the Oracle Cloud Console:

1. Hamburger menu → **Compute** → **Instances** → **Create instance**.
2. **Name:** `slipstream-helper-tokyo` (or wherever).
3. **Image:** Change → Canonical Ubuntu → `Ubuntu 22.04`.
4. **Shape:** Change → **Ampere** (ARM) → `VM.Standard.A1.Flex`.
    - Set **OCPUs: 2**, **Memory: 12 GB**. This is within the Always Free allocation (up to 4 OCPU / 24 GB total across all ARM instances).
5. **Networking:** leave defaults (new VCN with public subnet). Ensure "Assign a public IPv4 address" is checked.
6. **SSH keys:** paste your public key (or generate one and download the private key).
7. Click **Create**. Wait ~60 seconds for provisioning.

Note the **public IP** that appears on the instance page — you'll SSH to this and clients will connect to it.

---

## Step 3: Open the helper port on two firewalls (5 minutes)

Oracle blocks everything by default at **two layers**. You must open both.

### 3a. VCN Security List (cloud firewall)

1. From the instance page → **Primary VNIC** → click the **Subnet** link → **Security Lists** → **Default Security List**.
2. **Add Ingress Rule**:
    - Source CIDR: `0.0.0.0/0`
    - IP Protocol: **TCP**
    - Destination Port Range: `8001` (or `443` if you're adding Caddy for TLS)
3. Save.

### 3b. Instance iptables (OS firewall)

SSH in (username is `ubuntu` for Ubuntu images):

```bash
ssh ubuntu@<public-ip>
sudo iptables -I INPUT 6 -p tcp --dport 8001 -j ACCEPT
sudo netfilter-persistent save
```

Confirm: `curl http://<public-ip>:8001/` from your laptop should fail with "connection refused" (good — port is reachable, just no server yet) rather than hang forever (bad — firewall is still blocking).

---

## Step 4: Install the helper (5 minutes)

Still SSH'd into the VPS:

```bash
sudo apt-get update
sudo apt-get install -y python3-venv git

# Clone and install (replace with your fork/path)
git clone https://github.com/tdickers22-lgtm/slipstream /opt/slipstream
cd /opt/slipstream

# Generate a shared secret
SECRET=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
echo "SECRET: $SECRET"   # save this; your client needs it

# Run the provisioning script
sudo -E env SLIPSTREAM_SECRET="$SECRET" bash deploy/setup-helper.sh
```

Verify:

```bash
curl http://localhost:8001/health
# {"status":"ok"}

# And from your laptop:
curl http://<public-ip>:8001/health
# {"status":"ok"}
```

If the remote `curl` hangs, Step 3 wasn't completed — go back and check both firewall layers.

---

## Step 5: Wire up your local client (5 minutes)

On your laptop:

```bash
cd ~/path/to/slipstream
. venv/bin/activate   # or create one with python3 -m venv venv && pip install -e .

# Point coordinator's helpers.json at your Tokyo helper
echo '["http://<public-ip>:8001"]' > helpers.json

# Export the same secret
export SLIPSTREAM_COORDINATOR=http://localhost:8000
export SLIPSTREAM_SECRET=<paste-secret-from-step-4>

# Start coordinator in the background
SLIPSTREAM_HELPERS=helpers.json slipstream-coordinator > /tmp/coord.log 2>&1 &

# Smoke test
curl "$SLIPSTREAM_COORDINATOR/helpers"
# {"helpers":["http://<public-ip>:8001"]}

slipstream https://ftp.riken.jp/Linux/kernel.org/linux/kernel/v6.x/linux-6.1.tar.xz -o /tmp/test.tar.xz
# should show download progress through your Tokyo helper
```

By default, the client uses an adaptive chunk queue. It probes helpers when
`--max-helpers` selects a subset of the coordinator list. To pin a benchmark to
three helpers or a fixed chunk size:

```bash
slipstream "$URL" --max-helpers 3 --chunk-size 32m
```

If this works, you've proven the pipeline end-to-end. Now run the real benchmark.

---

## Step 6: Run the benchmark (20 minutes)

```bash
# (Optional) Install aria2c for a third comparison point
brew install aria2    # macOS
# apt-get install aria2   # Linux

# Run with 3 trials against a Japan-hosted kernel mirror
python bench/benchmark.py \
    https://ftp.riken.jp/Linux/kernel.org/linux/kernel/v6.x/linux-6.1.tar.xz \
    --methods curl,aria2c,slipstream \
    --trials 3 \
    --out bench/out/tokyo-v1
```

This downloads the file 9 times total (3 methods × 3 trials). A 130 MB file at 50 Mbps takes ~20s × 9 = ~3 min per URL. Plan ~20 min for a thorough run on a few URLs.

Results:
- `bench/out/tokyo-v1.md` — human-readable report (publish this)
- `bench/out/tokyo-v1.json` — raw traces (for charts, future runs)

---

## Step 7: Sanity-check the report

Open `bench/out/tokyo-v1.md`. Before publishing anything, confirm:

- [ ] **Integrity check section says ✅ for every URL.** If SHAs mismatch across methods, something is wrong — do not publish.
- [ ] **curl Mbps is much lower than slipstream Mbps.** If they're equal, the helper is either (a) colocated with you, (b) too far from the source, or (c) the source is already CDN-fronted near you. Re-pick URL or helper region.
- [ ] **Median across 3 trials is consistent.** If one trial is 5x the others, you're seeing caching or jitter — bump `--trials 5`.
- [ ] **Reported throughput ≤ your home downlink.** If you see 2 Gbps on a 1 Gbps plan, the math is wrong somewhere (unlikely, but check).

---

## Step 8: Publish

Put the markdown report in the repo at `bench/reports/YYYY-MM-DD.md` and commit it. Push. The report now has:

- Git-verifiable provenance (timestamps, your hostname, exact command invoked)
- Full raw data (JSON sidecar) so anyone can re-analyze
- SHA-256 integrity proof that all methods produced identical bytes

When you post to Hacker News or share with Hugging Face maintainers, link directly to the markdown report. Lead with the number ("4.2x faster on Tokyo→Montreal 130 MB download") and link as evidence.

---

## Optional: multi-region, multi-URL sweep

For a more defensible writeup, launch 3 helpers in different regions (Tokyo, Frankfurt, Sydney) and benchmark several URLs:

```bash
cat > helpers.json <<EOF
[
    "http://<tokyo-ip>:8001",
    "http://<frankfurt-ip>:8001",
    "http://<sydney-ip>:8001"
]
EOF

python bench/benchmark.py \
    https://ftp.riken.jp/Linux/kernel.org/linux/kernel/v6.x/linux-6.1.tar.xz \
    https://ftp.heanet.ie/mirrors/ubuntu-releases/24.04/ubuntu-24.04.1-live-server-amd64.iso \
    https://mirror.aarnet.edu.au/pub/ubuntu/releases/24.04/ubuntu-24.04.1-live-server-amd64.iso \
    --methods curl,slipstream \
    --trials 5 \
    --out bench/out/multi-region
```

This answers a stronger question: "for *any* corner of the internet, is slipstream faster?"

---

## Tearing it down

Oracle's Always Free tier is free forever, but idle ARM instances can be reclaimed. Options:

- **Keep it running** — it costs you nothing and serves as a permanent helper.
- **Stop it** — from the console, instance → **Stop**. You keep the IP assignment.
- **Terminate it** — destroys the VM completely. Do this if you don't plan to use it.

No credit card will be charged as long as you stay within Always Free limits.
