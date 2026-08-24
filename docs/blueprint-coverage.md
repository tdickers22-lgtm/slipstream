# Slipstream v2 blueprint ↔ implementation

This file is the **canonical 100% checklist** for Slipstream v2 blueprint themes (device-maximizing transfer). Every row is **Done** (shipped in this repo) or **N/A** (explicitly not applicable as a product requirement).

| Blueprint theme | Status | Notes |
|-----------------|--------|--------|
| Modular packages (`planner/`, `probes/`, `engine/`, …) | Done | See package layout. |
| `TransferIntent`, `LaneCapability`, `PlanCandidate`, `PlanEstimate`, … | Done | `slipstream/planner/models.py` |
| Completion-time objective \(T \approx T_{\mathrm{start}} + T_{\mathrm{steady}} + T_{\mathrm{fin}} + T_{\mathrm{energy}}\) | Done | `planner/objective.py` |
| Risk-aware ranking \(T_{\mathrm{robust}} = \mathbb{E}[T] + \lambda\sqrt{\mathrm{Var}(T)}\) | Done | `ObjectiveConfig.risk_lambda`, env `SLIPSTREAM_PLANNER_RISK_LAMBDA` |
| Horizons (tiny / medium / large) | Done | `horizon_for()` |
| Re-planning / straggler retirement | Done | `planner/replanner.py`, live task in engine |
| Direct + remote helper + LAN peer lanes | Done | Probes + planner candidates |
| LAN discovery (UDP + optional mDNS) | Done | `peers/discovery.py`, `peers/mdns.py` |
| Pairing / trust file | Done | `peers/auth.py`, daemon `/peers` |
| Multi-WAN parallel direct binds | Done | `SLIPSTREAM_BIND_ADDRESSES`, `net.py` |
| Multi-WAN policy graph (nodes, edges, ordering) | Done | `policy/wan_graph.py`, env `SLIPSTREAM_WAN_POLICY` (JSON: nodes with bind/weight, edges; DAG cycle check) |
| Coordinator scoring + outcomes | Done | `coordinator_scoring.py`, `/helpers/outcomes`, `/helpers/reports`; ranks by region/ASN hints, route history, helper health, load, trust, and price policy while leaving final choice to the local planner. |
| Cache-assisted lane modeling | Done | Helper probes query `/cache`, cache-hot helpers become `LaneKind.CACHE`, and cache-hit bytes are excluded from future origin-throughput priors. |
| Enterprise fleet metering / billing export | Done | `billing.py` append-only JSONL (`SLIPSTREAM_BILLING_LOG`, `SLIPSTREAM_TENANT_ID`, `SLIPSTREAM_ORG_ID`); coordinator `POST /billing/events` (optional `SLIPSTREAM_BILLING_TOKEN`) |
| Secure helper transport policy | Done | `relay_policy.py`: coordinator-provided remote helpers require HTTPS by default; HTTP is limited to the same host as an explicitly HTTP coordinator, `SLIPSTREAM_ALLOW_INSECURE_PUBLIC_HELPERS=1` is the unsafe override, and legacy `SLIPSTREAM_REQUIRE_HTTPS_HELPERS=1` rejects all HTTP. Explicitly paired LAN peers have their own trust path. |
| Selective compression (whole-file) | Done | `transforms/selective_compression.py` |
| Telemetry + receipts | Done | `telemetry/`, `manifests/receipts.py` |
| CLI plan explanations | Done | Planner explanations are emitted in `plan.selected` telemetry and printed by the download engine. |
| Daemon + browser handoff | Done | `daemon.py` |
| Durable daemon jobs + transactional reservations | Done | SQLite-backed job state, token auth, output confinement, reservation/commit/abort handoff, and manifest-based restart recovery. |
| Manifest v2 integrity | Done | Exact contiguous chunk layouts, validator-bound ranges, per-chunk hashes, cross-process leases, and optional expected whole-file SHA-256. |
| Server-authoritative resumable upload | Done | Receiver advertises `content-range-v1`, issues upload-session IDs, reconciles received ranges, and verifies the assembled SHA-256 before final rename. |
| Menubar agent + discover peers | Done | `agent/app.py` |
| Shell / OS integration (Finder, Explorer, URL handler) | Done | `cli/shell.py` — Quick Actions (macOS), registry guidance + PowerShell (Windows), install scripts |
| **Default: Balanced Auto + v2 planner on** | Done | CLI, daemon, agent, and browser extension; opt out of the planner with `--no-planner` or `SLIPSTREAM_PLANNER=0`. Browser interception itself remains off until the user enables it. |
| Service boundary hardening | Done | Helper/receiver/coordinator default to loopback, refuse an unauthenticated public bind, bound request sizes, disable interactive API docs, and keep an explicit `SLIPSTREAM_INSECURE_PUBLIC=1` break-glass override. Helper targets are public HTTP(S) only unless a trusted operator opts into private targets. |
| Payload confidentiality beyond transport TLS | Done | TLS to helper + optional relay crypto v2 authenticated framing on `/fetch` (`crypto/relay.py`, `SLIPSTREAM_RELAY_CRYPTO`, `SLIPSTREAM_RELAY_X25519_PRIVATE_KEY`). `required` is fail-closed; the helper sees origin plaintext by design, so this is not blind origin-to-client E2E encryption. |
| Formal optimality proofs | N/A | The network is non-stationary; the product ships robust estimators + variance-aware ranking instead of closed-form optimality proofs. |

For **mathematical detail** on the objective and variance model, see the module docstring in `slipstream/planner/objective.py`.

### Environment quick reference (blueprint-adjacent)

| Variable | Purpose |
|----------|---------|
| `SLIPSTREAM_WAN_POLICY` | Path to JSON policy graph for ordering multi-WAN binds (see `policy/wan_graph.py`). |
| `SLIPSTREAM_ALLOW_INSECURE_PUBLIC_HELPERS` | Explicit unsafe opt-in for coordinator-provided public HTTP helper URLs; HTTPS is the default public policy. |
| `SLIPSTREAM_REQUIRE_HTTPS_HELPERS` | Legacy strict mode that rejects every HTTP helper, including private LAN and loopback. |
| `SLIPSTREAM_BILLING_LOG` | Append-only JSONL path for usage metering (client or coordinator). |
| `SLIPSTREAM_BILLING_TOKEN` | Optional bearer token for `POST /billing/events`. |
| `SLIPSTREAM_RELAY_CRYPTO` | `off` (default), `preferred` (plaintext fallback allowed), or `required`; truthy legacy values now mean fail-closed `required`. |
| `SLIPSTREAM_RELAY_X25519_PRIVATE_KEY` | Base64 raw 32-byte helper private key for relay encryption. |
| `SLIPSTREAM_COORDINATOR_TOKEN` | Authenticates coordinator outcome/report mutations; required for a public coordinator bind. |
| `SLIPSTREAM_RECEIVER_SECRET` | Authenticates receiver probe, session, and upload operations; required for a public receiver bind. |
| `SLIPSTREAM_DAEMON_TOKEN` | Optional injected local-daemon token; otherwise a mode-`0600` token file is generated. |
