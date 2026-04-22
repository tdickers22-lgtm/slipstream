# Slipstream Long-Download Matrix

Generated: `2026-04-22T19:56:50.977781+00:00`
Runs analyzed: **2**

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

## Calibration

- Lane samples: `16`
- Transfer samples: `10`
- Parallelism efficiency: `1.05`
- Lane-rate CV: `0.211`
- `direct` rate factor: `1.1094` (median actual/planned `1.1876`)
- `remote_helper` rate factor: `1.0023` (median actual/planned `1.0036`)

Use this calibration with:

`SLIPSTREAM_PLANNER_CALIBRATION=docs/reports/slipstream-long-download-matrix-20260422/matrix-calibration.json`

Or install it as the default user calibration with:

`cp docs/reports/slipstream-long-download-matrix-20260422/matrix-calibration.json ~/.slipstream/planner-calibration.json`

## Artifacts

- Matrix JSON: `docs/reports/slipstream-long-download-matrix-20260422/matrix.json`
- Calibration JSON: `docs/reports/slipstream-long-download-matrix-20260422/matrix-calibration.json`
- PDF: `docs/reports/slipstream-long-download-matrix-20260422/matrix.pdf`
