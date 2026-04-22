# Slipstream Long-Download Matrix

Generated: `2026-04-22T22:32:34.496491+00:00`
Runs analyzed: **4**

## Results

| run | URL | trial | time | integrity | planner estimate | data transfer |
| --- | --- | --- | ---: | --- | ---: | ---: |
| `20260422-120956` | `https://ash-speed.hetzner.com/1GB.bin` | `curl` | 110.51s | BASELINE | n/a | n/a |
| `20260422-120956` | `https://ash-speed.hetzner.com/1GB.bin` | `direct-only` | 91.69s | PASS | 166.92s | 90.79s |
| `20260422-120956` | `https://ash-speed.hetzner.com/1GB.bin` | `legacy-with-peer` | 85.78s | PASS | 106.91s | 84.07s |
| `20260422-120956` | `https://ash-speed.hetzner.com/1GB.bin` | `planner-with-peer` | 132.18s | PASS | 139.64s | 128.72s |
| `20260422-120956` | `https://ash-speed.hetzner.com/1GB.bin` | `planner-fly-plus-peer` | 97.44s | PASS | 124.32s | 90.18s |
| `20260422-120956` | `https://ash-speed.hetzner.com/1GB.bin` | `forced-all-helpers` | 99.79s | PASS | 115.89s | 92.11s |
| `20260422-154635` | `https://ash-speed.hetzner.com/1GB.bin` | `curl` | 97.67s | BASELINE | n/a | n/a |
| `20260422-154635` | `https://ash-speed.hetzner.com/1GB.bin` | `direct-only` | 121.82s | PASS | 121.71s | 121.15s |
| `20260422-154635` | `https://ash-speed.hetzner.com/1GB.bin` | `legacy-with-peer` | 81.24s | PASS | 94.67s | 79.27s |
| `20260422-154635` | `https://ash-speed.hetzner.com/1GB.bin` | `planner-with-peer` | 87.62s | PASS | 92.35s | 85.79s |
| `20260422-154635` | `https://ash-speed.hetzner.com/1GB.bin` | `planner-fly-plus-peer` | 88.37s | PASS | 94.83s | 80.40s |
| `20260422-154635` | `https://ash-speed.hetzner.com/1GB.bin` | `forced-all-helpers` | 89.95s | PASS | 81.59s | 84.24s |
| `20260422-155859` | `https://ash-speed.hetzner.com/10GB.bin` | `curl` | 947.30s | BASELINE | n/a | n/a |
| `20260422-155859` | `https://ash-speed.hetzner.com/10GB.bin` | `direct-only` | 1057.38s | PASS | 964.91s | 1056.17s |
| `20260422-155859` | `https://ash-speed.hetzner.com/10GB.bin` | `legacy-with-peer` | 1046.80s | PASS | 1010.01s | 1043.66s |
| `20260422-155859` | `https://ash-speed.hetzner.com/10GB.bin` | `planner-with-peer` | 1783.37s | PASS | 1040.74s | 1777.44s |
| `20260422-155859` | `https://ash-speed.hetzner.com/10GB.bin` | `planner-fly-plus-peer` | 926.49s | PASS | 930.76s | 918.18s |
| `20260422-155859` | `https://ash-speed.hetzner.com/10GB.bin` | `forced-all-helpers` | 1179.66s | PASS | 870.82s | 1170.28s |

## Additional Transfers

| run | URL | plan | time | integrity | planner estimate | data transfer |
| --- | --- | --- | ---: | --- | ---: | ---: |
| `20260422-181142-postfix-hybrid2` | `https://ash-speed.hetzner.com/10GB.bin` | `hybrid: direct + top relays` | 1102.10s | PASS | 800.59s | 1102.10s |

## Calibration

- Lane samples: `29`
- Transfer samples: `16`
- Parallelism efficiency: `1.05`
- Lane-rate CV: `0.5738`
- `direct` rate factor: `1.0874` (median actual/planned `1.1271`)
- `remote_helper` rate factor: `1.0017` (median actual/planned `1.0021`)

Use this calibration with:

`SLIPSTREAM_PLANNER_CALIBRATION=docs/reports/slipstream-long-download-matrix-20260422/matrix-calibration.json`

Or install it as the default user calibration with:

`cp docs/reports/slipstream-long-download-matrix-20260422/matrix-calibration.json ~/.slipstream/planner-calibration.json`

## Artifacts

- Matrix JSON: `docs/reports/slipstream-long-download-matrix-20260422/matrix.json`
- Calibration JSON: `docs/reports/slipstream-long-download-matrix-20260422/matrix-calibration.json`
- PDF: `docs/reports/slipstream-long-download-matrix-20260422/matrix.pdf`
