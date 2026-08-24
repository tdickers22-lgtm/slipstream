"""Tunable constants used across the Slipstream client and engine."""

from __future__ import annotations

import os

import httpx

KIB = 1024
MIB = 1024 * KIB

DEFAULT_PROBE_BYTES = 256 * KIB
MAX_UPLOAD_PROBE_BYTES = 4 * MIB

MIN_AUTO_CHUNK = 32 * MIB
MAX_AUTO_CHUNK = 128 * MIB
TARGET_CHUNKS_PER_HELPER = 2

STREAM_CHUNK_SIZE = 64 * KIB
SMALL_FILE_THRESHOLD = 16 * MIB

DIRECT_BYPASS_FACTOR = 1.15
SLOW_HELPER_KEEP_FACTOR = 0.35

# Version 2 adds server-authoritative upload sessions and stricter structural
# validation.  Old partial-transfer state must be discarded instead of being
# interpreted under the new integrity rules.
MANIFEST_VERSION = 2

FETCH_TIMEOUT = httpx.Timeout(connect=15.0, read=120.0, write=60.0, pool=15.0)

DEFAULT_CHUNK_ATTEMPTS = 5
DEFAULT_COORDINATOR = "http://localhost:8000"


def relay_crypto_enabled_from_env() -> bool:
    """Application-layer relay encryption (X25519 + AES-GCM over /fetch).

    Set ``SLIPSTREAM_RELAY_CRYPTO=1`` (or ``true`` / ``yes`` / ``on``) when the
    helper advertises a relay public key in ``GET /health`` and ``cryptography``
    is installed on the client.
    """
    return relay_crypto_policy_from_env() != "off"


def relay_crypto_policy_from_env() -> str:
    """Return ``off``, ``preferred``, or fail-closed ``required`` policy.

    Historical truthy values now mean ``required`` so an operator asking for
    encryption can never silently receive plaintext.  ``preferred`` must be
    selected explicitly when best-effort compatibility is desired.
    """
    value = os.environ.get("SLIPSTREAM_RELAY_CRYPTO", "").strip().lower()
    if value == "preferred":
        return "preferred"
    if value in {"1", "true", "yes", "on", "required"}:
        return "required"
    return "off"


def planner_enabled_from_env() -> bool:
    """When unset, the v2 completion-time planner is enabled (blueprint default).

    Set ``SLIPSTREAM_PLANNER=0`` (or ``false`` / ``no`` / ``off``) to use the
    legacy v1 lane picker without passing ``--no-planner``.
    """
    v = os.environ.get("SLIPSTREAM_PLANNER", "").strip().lower()
    if not v:
        return True
    return v not in {"0", "false", "no", "off"}


def helper_upstream_hint_enabled_from_env() -> bool:
    """Opt-in helper Range-GET marker for private origins and lab harnesses."""
    v = os.environ.get("SLIPSTREAM_HELPER_SEND_UPSTREAM_HINT", "").strip().lower()
    return v in {"1", "true", "yes", "on"}

# Phase 2.1/2.4: when the direct path is already comfortably fast and the
# file is not huge, probing remote helpers costs more than any plausible
# parallelism gain. The floor was originally 50 Mbps, but with the Phase 2.4
# prior-discounted signal (max(probe, prior * 0.8)) that threshold was
# almost never crossed even on connections where direct was clearly fast
# enough. 30 Mbps is conservative enough that below it helpers can still
# plausibly add value, while above it medium files rarely amortize remote
# helper setup unless the helper path is already known to be excellent.
SKIP_HELPERS_FILE_SIZE_CEILING = 256 * MIB
SKIP_HELPERS_DIRECT_MBPS_FLOOR = 30.0

# Helpers can add this opt-in header on upstream Range GETs so private origins
# or lab harnesses can distinguish helper-originated fetches from end-user
# direct fetches without changing public URL shape.
HELPER_UPSTREAM_HINT_HEADER = "X-Slipstream-Helper"
HELPER_UPSTREAM_HINT_VALUE = "1"
# Below this chunk floor we refuse to split further even to enable more
# parallelism; otherwise TLS setup overhead swamps the transfer.
MIN_PARALLEL_CHUNK = 1 * MIB
