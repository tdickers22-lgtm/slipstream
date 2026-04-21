---
title: "Slipstream: Roadmap to an Adaptive Overlay Fetcher"
author: "Tobias Lafleur"
date: "2026-04-21"
---

# Slipstream: Roadmap to an Adaptive Overlay Fetcher

## Executive Summary

Slipstream already proves the core mechanism: for large files from distant,
non-CDN sources, geographically placed helpers can deliver meaningfully higher
throughput than a single direct `curl` connection.

The strongest current benchmark is the 3.4 GB Ubuntu ISO from RIKEN Japan to a
Montreal client:

| Method | Median throughput | Trial range |
| --- | ---: | ---: |
| `curl` | 48.92 Mbps | 48.24-57.48 Mbps |
| `slipstream` | 102.44 Mbps | 97.36-102.83 Mbps |

That is a 2.09x median speedup with matching SHA-256 output across all trials.
The result is strong because the file is large enough that setup overhead is
amortized, and the direct single-flow path leaves unused local downlink capacity.

The next version should not be positioned as only a download accelerator. The
stronger product is:

> A measurement-driven overlay fetcher that automatically chooses the fastest
> safe lane per file or chunk: direct, helper relay, or cached helper.

This changes Slipstream from a tool that sometimes beats `curl` into a system
that decides when to use `curl`, when to use helpers, and when to combine both.

## What Works Today

The current implementation has several important properties already in place:

- A CLI client that downloads byte ranges and writes them safely by offset.
- A helper service that streams exact source byte ranges.
- A coordinator that returns available helpers.
- Atomic `.part` output handling.
- SHA-256 benchmark verification.
- SSRF protections on helpers.
- Adaptive chunking and queue-based chunk assignment.
- Retry of failed chunks on another helper.
- Optional helper probing and helper scoring.

Implemented toward **§7 benchmark / reporting** and operator visibility: on
successful transfers the CLI prints **wall-clock seconds for the data phase**
(after probes and planner setup), optionally next to the planner’s **expected
completion estimate** for comparison; `transfer.completed` telemetry includes
**`wall_time_s`** and, when the planner ran, **`planner_expected_seconds`**.

Implemented toward **§4.3 local peers**, **§4.4 coordinator intelligence**,
**§4.6 upload planning**, and **§4.8/§4.9 hardening/instrumentation**:
LAN peer UDP discovery and daemon pairing endpoints, optional helper
advertisement, peer-backed upload relay discovery, helper-to-receiver upload
probes, coordinator helper outcome ingestion/re-ranking, optional HMAC-signed
resumable manifests, optional signed final receipts, and daemon cancellation
hooks for native UI control.

The 3.4 GB RIKEN result shows that the core system can turn a roughly 49 Mbps
direct path into a roughly 102 Mbps effective path with three helpers.

## What Does Not Work Reliably Yet

Slipstream is not universally faster. The benchmark results show four distinct
classes of behavior:

| Source type | Observed result | Reason |
| --- | --- | --- |
| Large distant non-CDN file | Slipstream wins strongly | Helper parallelism fills unused downlink capacity |
| CDN-fronted source | Slipstream loses or ties | Direct `curl` already uses a nearby optimized edge |
| Source with cloud IP distrust | Mixed results or failures | Helpers may be throttled or blocked |
| Small files | Overhead dominates | Probes, setup, and range requests cost too much |

The current implementation still has these product limitations:

- Direct `curl` is not part of the chunk scheduler.
- Helpers do not cache chunks.
- Helper selection is local and per-run, not based on long-lived telemetry.
- Benchmark reporting hides too much variance.
- Downloads are not resumable across process restarts.
- The system does not know when to bypass itself.
- Helper region diversity is limited.

## The Perfect Version

The ideal Slipstream is an adaptive fetch engine with multiple lanes:

```text
client
  |-- direct source/CDN lane
  |-- helper relay lane A
  |-- helper relay lane B
  |-- cached helper lane C
```

For each URL, the client should measure available lanes, choose a strategy, and
schedule chunks across the best lanes. The key idea is that helpers are not a
replacement for direct download. They are additional lanes. If the direct path
is already best, the system should use it.

The perfect version makes these decisions automatically:

- For CDN-fronted files: use direct path, or direct plus only helpers that prove
  faster.
- For far non-CDN files: use helpers near the origin.
- For unstable helpers: route around failures.
- For repeated public files: serve chunks from helper cache.
- For small files: skip helper relay unless latency probes prove an overlay path
  is faster.
- For large files: maximize sustained throughput with chunk scheduling.

## Major Changes Needed

### 1. Add Direct Path as a Worker

Today, Slipstream compares `curl` and helpers outside the scheduler. The next
version should include direct source fetching as another worker lane.

```text
worker 1: direct client -> source
worker 2: helper A -> source -> client
worker 3: helper B -> source -> client
worker 4: helper C -> source -> client
```

This fixes the CDN problem. If a nearby CDN edge is fastest, the direct worker
will win chunks naturally. If helpers are faster, they will win chunks. The user
does not need to know which case they are in.

Required changes:

- Implement direct ranged GET worker in the same scheduler as helper workers.
- Let all workers pull chunks from the same queue.
- Track per-worker throughput and error rates.
- Allow slow workers to receive fewer chunks over time.
- Disable helpers automatically if direct is clearly saturating the connection.

### 2. Use Adaptive Chunk Scheduling

Chunk size should not be as small as possible. Small chunks increase request
overhead, TLS setup, slow-start cost, helper CPU overhead, and source abuse
signals. Large chunks improve throughput but reduce load balancing.

The right design is adaptive:

- Start with a conservative chunk size based on file size and helper count.
- Measure chunk completion times per worker.
- Increase chunk size when throughput is stable.
- Decrease chunk size when tail latency or failure rate rises.
- Keep chunks large enough to last multiple seconds on long-haul links.

For the current RIKEN ISO result, large chunks are clearly better. The 134 MB
test was sensitive to chunk overhead; the 3.4 GB test amortized that overhead
and produced the strongest result.

### 3. Add Helper Cache

The biggest product upgrade is helper-side caching for public, immutable chunks.

First request:

```text
helper -> origin
helper -> client
helper stores chunk
```

Later request:

```text
helper cache -> client
```

This turns Slipstream from a relay into a small overlay CDN for public files.

Required changes:

- Cache by content identity, not just URL.
- Respect `Cache-Control`, `ETag`, `Last-Modified`, and URL signatures.
- Store chunk metadata: URL, range, size, validation headers, SHA-256.
- Evict by size, age, and popularity.
- Prevent cache poisoning through content hash validation.
- Let the client ask helpers whether a range is already cached.

Caching is where the product becomes much more useful for repeated downloads of
ISOs, model weights, datasets, public archives, and game assets.

### 4. Add Real Path Scoring

The scheduler should select lanes using actual measurements, not static rules.

Useful signals:

- Client to source TTFB and throughput.
- Client to helper RTT.
- Helper to source TTFB.
- Helper to source throughput.
- Full relay throughput from helper to client.
- Recent failure rate.
- Recent chunk completion time.
- Whether the helper already has the chunk cached.

For large files, throughput should dominate. For small files, latency should
dominate. A simple scoring model:

```text
large_file_score = relay_mbps * reliability_factor - retry_penalty
small_file_score = -(client_to_helper_rtt + helper_to_origin_ttfb)
cached_score = cache_hit_mbps * reliability_factor
```

The system should continuously update scores while a download is running.

### 5. Add Auto-Bypass

Slipstream should not always use helpers. It should quickly decide whether it is
worth using itself.

Example logic:

```text
if file_size < small_file_threshold:
    use direct unless overlay latency is clearly better

if direct probe saturates local downlink:
    use direct only

if helper probes are slower than direct:
    use direct only

if helpers are faster or more reliable:
    use direct + helpers, or helpers only
```

This changes the user experience from "try Slipstream and hope" to "Slipstream
chooses the fastest safe path."

### 6. Add Resumable Downloads

The current `.part` file handling protects correctness, but failed downloads do
not resume later. The next version should persist a manifest:

```json
{
  "url": "...",
  "size": 3405469696,
  "chunks": [
    {"start": 0, "end": 134217727, "status": "done", "sha256": "..."},
    {"start": 134217728, "end": 268435455, "status": "pending"}
  ]
}
```

Required changes:

- Persist chunk completion state.
- Verify completed chunks before trusting them.
- Resume pending or failed chunks.
- Support interrupted downloads cleanly.

### 7. Improve Benchmark Reporting

The benchmark report should show more than median throughput. Median is useful,
but it can hide bimodal behavior.

Add:

- Mean throughput.
- Min and max.
- Standard deviation.
- Failed trial count.
- Per-trial elapsed time.
- Coefficient of variation.
- Optional chart-friendly CSV export.
- Source file size.
- Effective wall-clock saved.

The 3.4 GB RIKEN benchmark is compelling because raw trials are stable. The
report should make that obvious.

### 8. Add Better Coordinator Intelligence

The coordinator should eventually do more than return a static helper list.

Future coordinator responsibilities:

- Track helper region, provider, and health.
- Track rolling client-to-helper and helper-to-origin performance.
- Group helpers by geography and network.
- Avoid helpers with recent source-specific failures.
- Return a ranked candidate set, not just all helpers.
- Avoid cloud IPs known to be blocked by specific sources.

The client should still verify performance locally, because internet routing
changes quickly.

## What Changes for Users

Current Slipstream:

```text
User guesses whether helpers will help.
Slipstream downloads through helpers.
Sometimes it wins, sometimes direct curl was better.
```

Perfect Slipstream:

```text
User runs one command.
Slipstream probes direct and helper lanes.
Slipstream picks direct, helper, cached helper, or hybrid mode.
Slow lanes get fewer chunks.
Failed chunks retry elsewhere.
Small files bypass helper overhead.
Large files fill the available downlink.
```

The user no longer needs to understand CDN-fronted sources, per-IP caps,
long-haul routing, or chunk size tuning.

## Implementation Plan

### Phase 1: Hybrid Direct Worker

- Add direct ranged GET worker.
- Put direct and helper workers into the same scheduler.
- Track per-worker throughput.
- Add auto-bypass if direct dominates.

Expected result: CDN-fronted sources stop being a failure mode.

### Phase 2: Smarter Scheduler

- Add adaptive chunk sizing.
- Add per-worker moving averages.
- Assign chunks based on measured speed and reliability.
- Keep large chunks for long-haul throughput.

Expected result: less manual tuning, fewer tail stalls.

### Phase 3: Cache

- Add helper disk cache.
- Add cache lookup endpoint.
- Add cache validation.
- Add cache eviction policy.

Expected result: repeated downloads become much faster, and Slipstream starts
acting like a small overlay CDN.

### Phase 4: Reporting and Publishable Benchmarks

- Add mean, median, min, max, standard deviation, and failure count.
- Add CSV export.
- Add a public benchmark matrix.
- Include positive and negative cases honestly.

Expected result: stronger public credibility and easier debugging.

### Phase 5: Coordinator Telemetry

- Helpers report health and recent performance.
- Coordinator returns ranked candidates.
- Client still performs final local validation.

Expected result: helper selection improves as the network grows.

## Risks

- Egress costs can become high with large files.
- Cloud helper IPs can be throttled or blocked.
- Caching public files introduces copyright and terms-of-service risk.
- Cache poisoning must be prevented with strong validation.
- Some sources do not support byte ranges.
- Some signed URLs expire or are not cacheable.
- "Perfect" routing is impossible because network conditions change constantly.

The goal is not literal perfection. The goal is measurement-driven adaptation:
use the best lane available right now, for this file, from this client.

## Recommended Positioning

Do not claim "5-20x faster downloads" as the main message.

Use this:

> Slipstream is an adaptive overlay fetcher for large files. It measures direct
> and helper paths, then fetches chunks through the fastest safe lanes. On a
> 3.4 GB Ubuntu ISO from RIKEN Japan to Montreal, three Sydney helpers delivered
> 102.4 Mbps median throughput versus 48.9 Mbps with curl, with identical
> SHA-256 output.

That claim is specific, true, and defensible.
