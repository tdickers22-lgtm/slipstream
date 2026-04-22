# Slipstream GB Download Planner Test Report

Generated: 2026-04-22T12:22:04-04:00
Repo: `/Users/tobiasdicker/slipstream`
Branch/head before report commit: `main` / `8bc1b09`

## Executive Summary

- Full pytest suite passed: 320 collected tests.
- Real 1 GiB Hetzner benchmark matrix completed all Slipstream modes with byte-for-byte SHA-256 matches.
- The forced-all-helpers case that previously regressed to 388.74s now completes in 99.79s in the final full matrix.
- A targeted 1 GiB forced-helper verification after calibration completed in 86.0s with planner estimate 94.9s.
- The parallel-direct experiment was backed out after real 1 GiB data showed endpoint throttling and worse throughput.

## Final 1 GiB Benchmark Matrix

URL: `https://ash-speed.hetzner.com/1GB.bin`
SHA-256: `9fd9dd5f52df2974eb7273c14fc2aa6bce71f3b4dc1f704e6875a87ae27e90a0`
Run dir: `/Users/tobiasdicker/slipstream/bench/runs/20260422-120956`

| trial | time | integrity | planner estimate | data transfer | size |
| --- | ---: | --- | ---: | ---: | ---: |
| curl | 110.51s | BASELINE | n/a | n/a | 1073741824B |
| direct-only | 91.69s | PASS | 166.9s | 90.8s | 1073741824B |
| legacy-with-peer | 85.78s | PASS | 106.9s | 84.1s | 1073741824B |
| planner-with-peer | 132.18s | PASS | 139.6s | 128.7s | 1073741824B |
| planner-fly-plus-peer | 97.44s | PASS | 124.3s | 90.2s | 1073741824B |
| forced-all-helpers | 99.79s | PASS | 115.9s | 92.1s | 1073741824B |

Final forced-helper lane split:
- `slipstream-helper-tdickers-3.fly.dev`: 37 chunks, 620.8 MB, 54.0 Mbps
- `slipstream-helper-tdickers-2.fly.dev`: 15 chunks, 251.7 MB, 22.2 Mbps
- `slipstream-helper-tdickers.fly.dev`: 12 chunks, 201.3 MB, 17.5 Mbps

## Earlier Failure Data

Run dir: `/Users/tobiasdicker/slipstream/bench/runs/20260422-113916`

| trial | time | integrity | note |
| --- | ---: | --- | --- |
| curl | 85.47s | BASELINE | reference download |
| direct-only | 114.73s | PASS | direct body validated |
| legacy-with-peer | 95.73s | PASS | direct selected |
| planner-with-peer | 146.79s | PASS | direct selected |
| planner-fly-plus-peer | 120.58s | PASS | relays selected, ETA too optimistic |
| forced-all-helpers | 388.74s | PASS | bad zero-chunk lane retirement caused single-helper tail |

The key bug was not integrity. SHA stayed correct. The problem was planning and live replanning for long downloads:
- The ETA model treated aggregate bandwidth as continuously divisible even when the engine was scheduling a small number of large chunks.
- The live replanner retired high-RTT zero-chunk helper lanes before their first large chunk had a fair chance to finish.
- Helper slow-start ramp correction assumed 256 KiB probes even after the engine started using 1 MiB probes for GB transfers.

## Targeted Post-Fix Verification

Run dir: `/Users/tobiasdicker/slipstream/bench/runs/20260422-120804-rampcal-verify`
Mode: `--mode helpers --planner --chunk-size 16m` with three Fly helpers.
Result: PASS, 1073741824 bytes, SHA-256 `9fd9dd5f52df2974eb7273c14fc2aa6bce71f3b4dc1f704e6875a87ae27e90a0`.
Observed transfer: 86.0s; planner estimate: 94.9s.

Targeted lane split:
- `slipstream-helper-tdickers-3.fly.dev`: 35 chunks, 587.2 MB, 56.3 Mbps
- `slipstream-helper-tdickers-2.fly.dev`: 15 chunks, 251.7 MB, 23.7 Mbps
- `slipstream-helper-tdickers.fly.dev`: 14 chunks, 234.9 MB, 21.9 Mbps

## Code Changes Covered

- Force destination helper probes for large explicit helpers/hybrid transfers unless `--skip-probe` is set.
- Raise helper probe floor to 512 KiB for >=512 MiB transfers and 1 MiB for >=1 GiB transfers.
- Pass actual chunk size into the ETA model and simulate greedy chunk scheduling for large multi-lane transfers.
- Give zero-chunk lanes a first-chunk grace window based on chunk size, lane Mbps, and RTT before retiring them.
- Scale helper slow-start correction down as probe size grows, preserving the old 256 KiB behavior while calibrating 1 MiB GB probes.
- Limit direct slow-start ramp correction to clearly slow direct probes below 25 Mbps.

## Validation

- `venv/bin/python -m pytest -q`: PASS
- `venv/bin/python -m pytest --collect-only`: 320 tests collected
- Full real 1 GiB matrix: PASS for all Slipstream outputs
- Targeted real 1 GiB forced-helper verification: PASS

## Artifact Locations

- PDF: `/Users/tobiasdicker/slipstream/docs/reports/slipstream-gb-download-20260422/slipstream-gb-download-test-report-20260422.pdf`
- Summary JSON: `/Users/tobiasdicker/slipstream/docs/reports/slipstream-gb-download-20260422/summary.json`
- Final benchmark log: `/Users/tobiasdicker/slipstream/bench/runs/20260422-120956/trial.log`
- Targeted verification log: `/Users/tobiasdicker/slipstream/bench/runs/20260422-120804-rampcal-verify/slipstream.log`
