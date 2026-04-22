# Slipstream Real Download Test Report

Generated: 2026-04-22 03:46:34 
Repo: `/Users/tobiasdicker/slipstream`
Branch/head: `main` / `5b9fc7d`

## Executive Summary

- Pytest: PASS, 301 tests collected and executed with exit code 0.
- Local stack: 5/5 runs passed with SHA-256 and size checks, covering 488.6 MB of local transfer data.
- External downloads: 12 successful Slipstream full-file outputs across public sources, all SHA-256 matched the curl baseline.
- External full-file bytes: 338.2 MB via curl baselines and 933.5 MB via successful Slipstream outputs.
- External failures recorded: 8; these are real current behavior, not ignored/mocked results.

## Commands/Harnesses Used

- `venv/bin/python -m pytest -q`
- `./scripts/run_local_stack_test.sh auto|helpers|auto-large|helpers-large`
- `./scripts/demo_relay_beats_direct.sh` with isolated `SLIPSTREAM_PRIORS` for the passing run
- `./bench/phase2_real.sh` against Python.org, Google Go downloads, Hetzner speed test, and Riken/kernel.org mirror

## Local Stack Results

| mode | bytes | ok | sha256 | helper lane | telemetry | run dir |
| --- | ---: | --- | --- | --- | ---: | --- |
| auto | 2097152 | True | True | False | 3 | `run-20260422-033601` |
| helpers | 25165824 | True | True | True | 3 | `run-20260422-033609` |
| auto-large | 125829120 | True | True | False | 3 | `run-20260422-033614` |
| helpers-large | 209715200 | True | True | True | 3 | `run-20260422-033621` |
| demo-asymmetric-auto | 125829120 | True | True | True |  | `demo-asym-20260422-033731` |

## External Download Results

### https://www.python.org/ftp/python/3.12.7/Python-3.12.7.tgz

| trial | status | time | size | sha prefix |
| --- | --- | ---: | ---: | --- |
| curl | BASELINE | 2.24s | 27016272B | 73ac8fe78022 |
| direct-only | FAIL | 0.26s | no output |  |
| legacy-with-peer | PASS | 2.97s | 27016272B | 73ac8fe78022 |
| planner-with-peer | PASS | 3.00s | 27016272B | 73ac8fe78022 |
| planner-fly-plus-peer | PASS | 2.96s | 27016272B | 73ac8fe78022 |
| forced-all-helpers | PASS | 3.86s | 27016272B | 73ac8fe78022 |

### https://ash-speed.hetzner.com/100MB.bin

| trial | status | time | size | sha prefix |
| --- | --- | ---: | ---: | --- |
| curl | BASELINE | 11.89s | 104857600B | 29c1b58304c8 |
| direct-only | FAIL | 0.38s | no output |  |
| legacy-with-peer | FAIL | 0.31s | no output |  |
| planner-with-peer | FAIL | 0.32s | no output |  |
| planner-fly-plus-peer | FAIL | 0.33s | no output |  |
| forced-all-helpers | FAIL | 0.34s | no output |  |

### https://dl.google.com/go/go1.23.2.darwin-arm64.tar.gz

| trial | status | time | size | sha prefix |
| --- | --- | ---: | ---: | --- |
| curl | BASELINE | 5.77s | 71637661B | d87031194fe3 |
| direct-only | FAIL | 0.40s | no output |  |
| legacy-with-peer | PASS | 7.07s | 71637661B | d87031194fe3 |
| planner-with-peer | PASS | 6.91s | 71637661B | d87031194fe3 |
| planner-fly-plus-peer | PASS | 6.23s | 71637661B | d87031194fe3 |
| forced-all-helpers | PASS | 7.21s | 71637661B | d87031194fe3 |

### https://ftp.riken.jp/Linux/kernel.org/linux/kernel/v6.x/linux-6.1.tar.xz

| trial | status | time | size | sha prefix |
| --- | --- | ---: | ---: | --- |
| curl | BASELINE | 18.60s | 134728520B | 2ca1f17051a4 |
| direct-only | FAIL | 0.83s | no output |  |
| legacy-with-peer | PASS | 27.86s | 134728520B | 2ca1f17051a4 |
| planner-with-peer | PASS | 22.49s | 134728520B | 2ca1f17051a4 |
| planner-fly-plus-peer | PASS | 33.82s | 134728520B | 2ca1f17051a4 |
| forced-all-helpers | PASS | 13.76s | 134728520B | 2ca1f17051a4 |

## Findings

1. Successful Slipstream downloads were real network transfers and every PASS row matched the curl SHA-256 baseline byte-for-byte.
2. `--mode direct` with the default v2 planner failed on the HEAD-good public sources with `error: no usable download lane`. The current engine skips direct probing in direct mode, but the planner still needs a direct lane to build a direct-mode plan.
3. The Hetzner 100 MB object proved a source compatibility gap: `curl` downloaded it and the Range pre-flight returned 206, but HEAD disconnected, so all Slipstream modes aborted before transfer.
4. The first asymmetric local demo using canonical priors selected direct despite a slow fresh direct probe and was stopped after crawling on the throttled path. Rerunning with isolated fresh priors selected the helper relay and passed. That suggests stale priors need stronger current-probe correction or aging.
5. On the Riken/kernel mirror, forced Fly helpers beat curl in this run: 13.76s versus 18.60s, with matching SHA-256. Planner auto still chose direct because measured relay probes were weak/noisy.

## Artifact Locations

- PDF: `docs/reports/slipstream-real-download-20260422/slipstream-real-download-test-report-20260422.pdf`
- Summary JSON: `docs/reports/slipstream-real-download-20260422/summary.json`
- Raw external artifacts: ignored under `bench/runs/20260422-033748`, `033824`, `033903`, `033952`
- Raw local artifacts: ignored under `.slipstream-local-runs/run-20260422-033601`, `033609`, `033614`, `033621`, and `demo-asym-20260422-033731`

