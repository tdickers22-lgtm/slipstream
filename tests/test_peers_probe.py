"""Tests for the TwoLegProbe model and its HelperProbe projection."""

from __future__ import annotations

from slipstream.peers.probe import TwoLegProbe


def test_effective_mbps_is_bottleneck() -> None:
    probe = TwoLegProbe(
        url="http://a:8001", ok=True, leg_a_mbps=50.0, leg_b_mbps=500.0
    )
    assert probe.effective_mbps == 50.0


def test_effective_mbps_zero_if_either_leg_missing() -> None:
    assert TwoLegProbe(url="http://a", ok=True, leg_a_mbps=0.0, leg_b_mbps=500.0).effective_mbps == 0.0
    assert TwoLegProbe(url="http://a", ok=True, leg_a_mbps=100.0, leg_b_mbps=0.0).effective_mbps == 0.0


def test_to_helper_probe_projects_effective() -> None:
    probe = TwoLegProbe(
        url="http://a:8001", ok=True,
        leg_a_mbps=80.0, leg_b_mbps=400.0,
        leg_a_rtt_ms=30.0, leg_b_rtt_ms=2.0,
        name="laptop",
        probe_bytes=4096,
        auth_secret="peer-secret",
    )
    helper = probe.to_helper_probe()
    assert helper.ok
    assert helper.probe_mbps == 80.0
    assert helper.origin_probe_mbps == 80.0
    assert helper.probe_bytes == 4096
    assert helper.region == "laptop"
    assert helper.auth_secret == "peer-secret"


def test_to_helper_probe_preserves_failure() -> None:
    probe = TwoLegProbe(url="http://a:8001", ok=False, error="leg A failed")
    helper = probe.to_helper_probe()
    assert not helper.ok
    assert helper.error == "leg A failed"
