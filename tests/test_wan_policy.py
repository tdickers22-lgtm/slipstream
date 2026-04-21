"""WAN policy graph (multi-WAN ordering)."""

from __future__ import annotations

import json

from slipstream.policy.wan_graph import (
    WanEdge,
    WanNode,
    WanPolicy,
    _has_cycle,
    load_wan_policy,
    order_bind_addresses,
)


def test_order_bind_addresses_by_weight() -> None:
    policy = WanPolicy(
        nodes=(
            WanNode(id="a", bind="10.0.0.1", weight=1.0),
            WanNode(id="b", bind="192.168.1.2", weight=3.0),
        ),
        edges=(),
    )
    assert order_bind_addresses(["10.0.0.1", "192.168.1.2"], policy) == [
        "192.168.1.2",
        "10.0.0.1",
    ]


def test_has_cycle_detects_loop() -> None:
    ids = {"a", "b"}
    edges = (WanEdge("a", "b", 1.0), WanEdge("b", "a", 1.0))
    assert _has_cycle(ids, edges) is True


def test_has_cycle_acyclic() -> None:
    ids = {"a", "b", "c"}
    edges = (WanEdge("a", "b", 1.0), WanEdge("a", "c", 1.0))
    assert _has_cycle(ids, edges) is False


def test_load_wan_policy_from_file(tmp_path, monkeypatch) -> None:
    p = tmp_path / "wan.json"
    p.write_text(
        json.dumps(
            {
                "nodes": [
                    {"id": "wifi", "bind": "10.0.0.5", "weight": 2.0},
                ],
                "edges": [],
            }
        )
    )
    monkeypatch.setenv("SLIPSTREAM_WAN_POLICY", str(p))
    pol = load_wan_policy()
    assert pol is not None
    assert len(pol.nodes) == 1
    assert pol.nodes[0].bind == "10.0.0.5"


def test_load_wan_policy_missing_file(monkeypatch) -> None:
    monkeypatch.setenv("SLIPSTREAM_WAN_POLICY", "/nonexistent/wan.json")
    assert load_wan_policy() is None
