"""Phase 2.1: auto-mode skip-helpers-discovery heuristic."""

from __future__ import annotations

from slipstream.constants import MIB, SKIP_HELPERS_DIRECT_MBPS_FLOOR, SKIP_HELPERS_FILE_SIZE_CEILING
from slipstream.engine.download import _auto_skip_helpers_reason
from slipstream.models import DirectProbe


def _probe(mbps: float, ok: bool = True) -> DirectProbe:
    return DirectProbe(ok=ok, probe_mbps=mbps, first_byte_ms=50.0, score=mbps)


def test_skip_small_file_fast_direct() -> None:
    reason = _auto_skip_helpers_reason(
        "auto", size=27 * MIB, direct_probe=_probe(80)
    )
    assert reason, "should skip helpers for a fast-direct medium file"


def test_dont_skip_large_file() -> None:
    reason = _auto_skip_helpers_reason(
        "auto", size=SKIP_HELPERS_FILE_SIZE_CEILING + 1, direct_probe=_probe(200)
    )
    assert not reason


def test_dont_skip_slow_direct() -> None:
    reason = _auto_skip_helpers_reason(
        "auto", size=27 * MIB,
        direct_probe=_probe(SKIP_HELPERS_DIRECT_MBPS_FLOOR - 1),
    )
    assert not reason


def test_skip_medium_file_when_high_rtt_direct_probe_ramps_above_floor() -> None:
    direct = DirectProbe(ok=True, probe_mbps=7.5, first_byte_ms=300.0, score=7.5)
    reason = _auto_skip_helpers_reason(
        "auto",
        size=134 * MIB,
        direct_probe=direct,
    )

    assert reason
    assert "ramp-adjusted" in reason


def test_dont_skip_hybrid_mode() -> None:
    """User explicitly asked for hybrid; don't override their request."""
    reason = _auto_skip_helpers_reason(
        "hybrid", size=27 * MIB, direct_probe=_probe(200)
    )
    assert not reason


def test_dont_skip_helpers_mode() -> None:
    reason = _auto_skip_helpers_reason(
        "helpers", size=27 * MIB, direct_probe=_probe(200)
    )
    assert not reason


def test_dont_skip_without_direct_probe() -> None:
    reason = _auto_skip_helpers_reason("auto", size=27 * MIB, direct_probe=None)
    assert not reason


def test_dont_skip_when_direct_probe_failed() -> None:
    reason = _auto_skip_helpers_reason(
        "auto", size=27 * MIB, direct_probe=_probe(0, ok=False)
    )
    assert not reason


class TestPriorAwareSkip:
    """Phase 2.4: a learned prior should unblock the skip heuristic when
    probes undersell direct throughput (TCP slow-start on 256 KB probes)."""

    def test_prior_unblocks_skip_when_probe_is_pessimistic(
        self, tmp_path
    ) -> None:
        from slipstream.planner.priors import PriorsStore

        priors = PriorsStore(path=tmp_path / "priors.json")
        priors.update("https://x.example/f", "direct", mbps=80.0, rtt_ms=100.0)

        # Probe is way below the floor, but prior 80 * 0.8 = 64 >= 50 floor.
        reason = _auto_skip_helpers_reason(
            "auto", size=27 * MIB,
            direct_probe=_probe(5),
            priors=priors,
            destination_url="https://x.example/f",
        )
        assert reason
        assert "prior" in reason

    def test_prior_below_floor_doesnt_unblock(self, tmp_path) -> None:
        from slipstream.planner.priors import PriorsStore

        priors = PriorsStore(path=tmp_path / "priors.json")
        priors.update("https://x.example/f", "direct", mbps=20.0, rtt_ms=100.0)

        # Prior 20 * 0.8 = 16 < 50 floor; probe 5 < floor; stays below.
        reason = _auto_skip_helpers_reason(
            "auto", size=27 * MIB,
            direct_probe=_probe(5),
            priors=priors,
            destination_url="https://x.example/f",
        )
        assert not reason

    def test_no_destination_url_means_no_prior_lookup(self, tmp_path) -> None:
        from slipstream.planner.priors import PriorsStore

        priors = PriorsStore(path=tmp_path / "priors.json")
        priors.update("https://x.example/f", "direct", mbps=200.0, rtt_ms=100.0)

        reason = _auto_skip_helpers_reason(
            "auto", size=27 * MIB, direct_probe=_probe(5),
            priors=priors, destination_url=None,
        )
        assert not reason

    def test_probe_wins_when_already_fast_enough(self, tmp_path) -> None:
        """Probe >= floor already; prior shouldn't downgrade it."""
        from slipstream.planner.priors import PriorsStore

        priors = PriorsStore(path=tmp_path / "priors.json")
        priors.update("https://x.example/f", "direct", mbps=10.0, rtt_ms=100.0)

        reason = _auto_skip_helpers_reason(
            "auto", size=27 * MIB,
            direct_probe=_probe(80),
            priors=priors,
            destination_url="https://x.example/f",
        )
        assert reason  # still skips based on the 80 Mbps probe
