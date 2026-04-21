# Slipstream v2 blueprint ↔ implementation

Cross-reference for the Slipstream v2 blueprint (device-maximizing transfer). “Done” means shipped in this repo at a **prototype-to-product** level, not that every line of the essay is formally verified.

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
| Coordinator scoring + outcomes | Done | `coordinator_scoring.py`, `/helpers/outcomes` |
| TLS-only helper policy | Done | `relay_policy.py`, `SLIPSTREAM_REQUIRE_HTTPS_HELPERS` |
| Selective compression (whole-file) | Done | `transforms/selective_compression.py` |
| Telemetry + receipts | Done | `telemetry/`, `manifests/receipts.py` |
| Daemon + browser handoff | Done | `daemon.py` |
| Menubar agent + discover peers | Done | `agent/app.py` |
| Shell / Finder shortcuts helper | Done | `cli/shell.py` |
| **Default: v2 planner on** | Done | CLI + daemon; opt out with `--no-planner` or `SLIPSTREAM_PLANNER=0` |
| Full OS Finder/Explorer native plugins | Partial | User installs Quick Action / registry from `slipstream shell install` |
| End-to-end payload encryption beyond TLS | Partial | TLS + optional AEAD over `/fetch` (X25519 + HKDF + AES-GCM frames; `SLIPSTREAM_RELAY_CRYPTO`, helper `SLIPSTREAM_RELAY_X25519_PRIVATE_KEY`). Not helper-blind E2E over arbitrary HTTP. |
| Multi-WAN as arbitrary policy graph | Partial | Binds only; no full SD-WAN control plane |
| Enterprise fleet / billing | Not done | Coordinator is file-based |
| Formal optimality proofs | N/A | Network is non-stationary; we use estimators + robust ranking |

For **mathematical detail** on the objective and variance model, see the module docstring in `slipstream/planner/objective.py`.
