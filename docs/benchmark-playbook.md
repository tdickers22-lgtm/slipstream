# Benchmark Playbook

Use this playbook to measure Slipstream without accidentally benchmarking a
cache, a CDN edge, or a warm-up artifact. A negative result is still a valid
result: the product should choose direct when relays cannot improve completion
time.

## 1. State the hypothesis first

A defensible run answers one narrow question:

> From this client, for this immutable object, does Slipstream's default plan
> complete faster than a normal single `curl` transfer without changing bytes?

Record before testing:

- client city/region, access type, and measured downlink;
- helper provider/region and machine shape;
- source hostname, approximate region, size, ETag/Last-Modified, and publisher
  SHA-256 when one exists;
- Slipstream version and exact git commit;
- whether helper caching and relay crypto were enabled;
- UTC start time and every command used.

The favorable topology is client ↔ distant origin with a helper near that
origin. A helper near the client usually adds overhead. A CDN that already
serves the object near the client leaves little for a relay to improve.

## 2. Provision one measured helper

Any small VPS is enough for a first run. Check the provider's current compute
and egress pricing instead of copying a cost estimate from this repository.

OCI can be a no-cost option for eligible accounts, but capacity and tenancy
limits apply. Oracle's [current Free Tier documentation](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier.htm)
lists an aggregate Always Free Ampere allowance of 2 OCPUs and 12 GB of memory;
do not use the old 4 OCPU/24 GB figure. Select the current Ubuntu 24.04 image
family shown in Oracle's [OCI image catalog](https://docs.oracle.com/en-us/iaas/images/ubuntu-2404/),
not a dated image name copied from a screenshot.

For OCI:

1. Choose the home region carefully; Always Free compute is tied to it.
2. Create an Ampere `VM.Standard.A1.Flex` instance with 1 OCPU and 6 GB RAM.
3. Select the latest Canonical Ubuntu 24.04 aarch64 image.
4. Assign a public IP and add a DNS `A` record such as
   `helper-tokyo.example.com`.
5. Permit inbound TCP `22`, `80`, and `443`. Do **not** expose port `8001`.

The same network layout applies at another provider: SSH and the TLS proxy are
public; the Slipstream process remains on loopback.

## 3. Install a pinned helper

Generate a URL-safe token on your client, save it in a password manager, then
use that same value while installing the helper. The benchmark client needs it
later.

```bash
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
```

On the helper, fetch the reviewed commit and run the hardened installer. The
placeholder below must be replaced with the full post-audit commit SHA:

```bash
REF='full-reviewed-commit-sha'
git clone --filter=blob:none \
  https://github.com/tdickers22-lgtm/slipstream.git
cd slipstream
git fetch --force --depth=1 origin "$REF"
git checkout --detach FETCH_HEAD

SECRET='token-generated-and-saved-on-the-client'
sudo -E env \
  SLIPSTREAM_SECRET="$SECRET" \
  SLIPSTREAM_REF="$REF" \
  bash deploy/setup-helper.sh
```

After a `v0.3.0` tag is actually published, it can replace the SHA. The
installer has no default ref on purpose. `main` is a mutable, explicit
development-only choice, not a reproducible production pin.

The installer runs the helper as a non-root user on `127.0.0.1:8001`. Put it
behind TLS; this Caddy example is sufficient once DNS resolves to the host:

```caddyfile
helper-tokyo.example.com {
    reverse_proxy 127.0.0.1:8001
}
```

See Caddy's [official install guide](https://caddyserver.com/docs/install) for
your distribution. Then validate the public endpoint from the client:

```bash
export SLIPSTREAM_SECRET='token-from-the-helper-install'
export HELPER_URL='https://helper-tokyo.example.com'

curl --fail "$HELPER_URL/health"
curl --fail \
  -H "Authorization: Bearer $SLIPSTREAM_SECRET" \
  "$HELPER_URL/auth-check"
```

The second request must fail with a wrong token. The helper rejects private,
loopback, link-local, metadata, and unsafe redirect targets by default. Never
set `SLIPSTREAM_ALLOW_PRIVATE_TARGETS=1` on this public benchmark helper.

### Disable helper caching for a cold-path benchmark

Repeated Slipstream runs can otherwise become cache hits while `curl` still
fetches the origin. On the helper, add this line to
`/etc/slipstream/helper.env` and restart:

```ini
SLIPSTREAM_CACHE_MAX_BYTES=0
```

```bash
sudo systemctl restart slipstream-helper
sudo systemctl status --no-pager slipstream-helper
```

Run a separate, clearly labeled experiment if cache-assisted performance is
what you intend to measure.

## 4. Configure the client

Use a clean virtual environment and expose the one helper through a local,
loopback-only coordinator:

```bash
REF='same-full-reviewed-commit-sha-used-on-the-helper'
git clone https://github.com/tdickers22-lgtm/slipstream.git slipstream-client
cd slipstream-client
git fetch --force --depth=1 origin "$REF"
git checkout --detach FETCH_HEAD
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[relay]'

printf '["%s"]\n' "$HELPER_URL" > helpers.json
SLIPSTREAM_HELPERS=helpers.json slipstream-coordinator \
  > /tmp/slipstream-coordinator.log 2>&1 &
export SLIPSTREAM_COORDINATOR=http://127.0.0.1:8000

slipstream --version
curl --fail "$SLIPSTREAM_COORDINATOR/helpers"
```

For the normal product comparison, leave `SLIPSTREAM_RELAY_CRYPTO=off` or use
the policy you actually plan to ship. If testing application-layer relay
encryption, install the `relay` extra on both ends and set
`SLIPSTREAM_RELAY_CRYPTO=required`; a negotiation problem must then stop the
transfer instead of silently falling back to plaintext.

## 5. Qualify the source

Use a large, immutable, publicly retrievable object. Check the URL on the day
of the run; mirror paths and point releases change. The current Ubuntu Server
LTS download is listed on [Canonical's official download page](https://ubuntu.com/download/server),
but a CDN-served Ubuntu image may be a poor topology test.

```bash
export URL='https://origin.example/path/large-immutable-object'

curl --fail --silent --show-error --head "$URL"
curl --fail --silent --show-error \
  -H 'Range: bytes=0-0' -D - -o /dev/null "$URL"
```

The range request should return `206`, an exact `Content-Range`, and a stable
strong `ETag` or `Last-Modified`. Slipstream deliberately avoids parallel
range assembly when it cannot bind chunks to one source version unless the
caller supplies a trusted whole-file `--sha256`.

Before timing, run one transfer through each path to catch configuration
errors. Do not include these in results:

```bash
slipstream "$URL" --mode direct -o /tmp/direct-smoke.bin
slipstream "$URL" --mode helpers --probe-helpers -o /tmp/helper-smoke.bin
cmp /tmp/direct-smoke.bin /tmp/helper-smoke.bin
rm -f /tmp/direct-smoke.bin /tmp/helper-smoke.bin
```

## 6. Run the product benchmark

Use at least five trials. The default Balanced Auto policy is the product being
measured; it is allowed to skip a relay when direct is already sufficient.

```bash
export SLIPSTREAM_DOWNLINK_CAP_MBPS=110  # replace with your measured link
unset SLIPSTREAM_ARGS

python bench/benchmark.py "$URL" \
  --methods curl,slipstream \
  --trials 5 \
  --out bench/out/balanced-auto
```

Then run a diagnostic helper-only series. Keep it separate from the product
claim so a forced topology is never presented as the default behavior:

```bash
export SLIPSTREAM_ARGS='--mode helpers --probe-helpers'
python bench/benchmark.py "$URL" \
  --methods curl,slipstream \
  --trials 5 \
  --out bench/out/helper-only
unset SLIPSTREAM_ARGS
```

The harness writes Markdown, JSON, and CSV sidecars. It hashes each successful
artifact and deletes the temporary file after measurement.

## 7. Review before publishing

- All successful methods for a URL must have the same SHA-256. A mismatch
  invalidates the run.
- Publish median, dispersion, failures, and all raw trials—not only the fastest
  sample.
- Keep cold-cache and warm-cache runs separate.
- Treat the first trial as evidence, not disposable noise. If it differs,
  explain DNS, TLS, Machine wake-up, or cache state explicitly.
- Report both Balanced Auto and forced helper-only results.
- Throughput above the measured client link is a red flag.
- Do not discard URLs where Slipstream loses; explain the topology and planner
  decision.
- Redact signed URL queries and credentials before publishing commands or logs.

Commit the `.md`, `.json`, and `.csv` result files together under a dated
directory such as `bench/reports/2026-07-13/`. Include `git rev-parse HEAD` and
the helper ref in the report notes.

## 8. Tear down and check billing

Stop or delete paid resources when the experiment ends, then inspect the
provider's billing dashboard. At OCI, Always Free eligibility does not make
capacity guaranteed, and idle instances may be reclaimed under Oracle's
current terms. At Fly.io, there is no general free tier for new accounts; see
Fly's [current cost-management guide](https://fly.io/docs/about/cost-management/).
