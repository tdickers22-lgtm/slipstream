"""Multi-WAN policy graph: JSON file describing uplink nodes, weights, and edges.

This is the blueprint “policy graph” control plane: operators declare nodes (bind
addresses), relative weights, and optional edges. The client uses node weights to
order parallel direct binds; edges are validated (DAG) and reserved for future
routing rules (e.g. failover ordering).

Env: ``SLIPSTREAM_WAN_POLICY`` — path to a JSON file, e.g.::

    {
      "nodes": [
        {"id": "wifi", "bind": "192.168.1.10", "weight": 2.0},
        {"id": "lte", "bind": "10.0.0.5", "weight": 1.0}
      ],
      "edges": [{"from": "wifi", "to": "lte", "cost": 1.0}]
    }
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("slipstream.policy.wan_graph")


@dataclass(frozen=True)
class WanNode:
    """One uplink in the policy graph."""

    id: str
    bind: str | None
    weight: float


@dataclass(frozen=True)
class WanEdge:
    """Directed edge between node ids (policy relationships, failover hints)."""

    from_id: str
    to_id: str
    cost: float


@dataclass(frozen=True)
class WanPolicy:
    """Parsed WAN policy graph."""

    nodes: tuple[WanNode, ...]
    edges: tuple[WanEdge, ...]


def _has_cycle(node_ids: set[str], edges: tuple[WanEdge, ...]) -> bool:
    """Return True if edges among ``node_ids`` contain a directed cycle."""
    adj: dict[str, list[str]] = {n: [] for n in node_ids}
    for e in edges:
        if e.from_id in node_ids and e.to_id in node_ids:
            adj[e.from_id].append(e.to_id)
    visited: set[str] = set()
    rec_stack: set[str] = set()

    def dfs(u: str) -> bool:
        visited.add(u)
        rec_stack.add(u)
        for v in adj.get(u, []):
            if v not in visited:
                if dfs(v):
                    return True
            elif v in rec_stack:
                return True
        rec_stack.remove(u)
        return False

    for n in node_ids:
        if n not in visited:
            if dfs(n):
                return True
    return False


def load_wan_policy() -> WanPolicy | None:
    """Load policy from ``SLIPSTREAM_WAN_POLICY`` if set and valid."""
    raw = os.environ.get("SLIPSTREAM_WAN_POLICY", "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser()
    if not p.exists():
        log.warning("SLIPSTREAM_WAN_POLICY file not found: %s", p)
        return None
    try:
        data = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError) as e:
        log.warning("invalid WAN policy JSON %s: %s", p, e)
        return None
    if not isinstance(data, dict):
        return None
    nodes: list[WanNode] = []
    for n in data.get("nodes", []) or []:
        if not isinstance(n, dict):
            continue
        nid = str(n.get("id", "")).strip()
        if not nid:
            continue
        bind = n.get("bind")
        bind_s = str(bind).strip() if bind is not None and str(bind).strip() else None
        try:
            w = float(n.get("weight", 1.0))
        except (TypeError, ValueError):
            w = 1.0
        nodes.append(WanNode(id=nid, bind=bind_s, weight=w))
    edges: list[WanEdge] = []
    for e in data.get("edges", []) or []:
        if not isinstance(e, dict):
            continue
        a = str(e.get("from", "")).strip()
        b = str(e.get("to", "")).strip()
        if not a or not b:
            continue
        try:
            c = float(e.get("cost", 1.0))
        except (TypeError, ValueError):
            c = 1.0
        edges.append(WanEdge(from_id=a, to_id=b, cost=c))
    policy = WanPolicy(nodes=tuple(nodes), edges=tuple(edges))
    ids = {n.id for n in policy.nodes}
    for e in policy.edges:
        if e.from_id not in ids or e.to_id not in ids:
            log.warning(
                "WAN policy edge %s -> %s references unknown node id",
                e.from_id,
                e.to_id,
            )
    if policy.edges and ids and _has_cycle(ids, policy.edges):
        log.warning("WAN policy edges contain a cycle; ignoring edge semantics for ordering")
    return policy


def order_bind_addresses(addresses: list[str], policy: WanPolicy | None) -> list[str]:
    """Order ``SLIPSTREAM_BIND_ADDRESSES`` by policy node weights (descending)."""
    if not addresses:
        return []
    if not policy or not policy.nodes:
        return list(addresses)
    weight_by_bind: dict[str, float] = {}
    for n in policy.nodes:
        if n.bind:
            weight_by_bind[n.bind] = max(weight_by_bind.get(n.bind, 0.0), n.weight)
    for a in addresses:
        weight_by_bind.setdefault(a, 1.0)
    return sorted(addresses, key=lambda a: (-weight_by_bind.get(a, 1.0), a))
