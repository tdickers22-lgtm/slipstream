"""Optional HMAC signing for resumable transfer manifests."""

from __future__ import annotations

import hmac
import json
import os
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

from ..utils import atomic_write_json

SIGNATURE_FIELD = "_signature"
SIGNATURE_ALG = "hmac-sha256"


def manifest_signing_key() -> bytes | None:
    """Return the configured manifest signing key, if signing is enabled."""
    raw = os.environ.get("SLIPSTREAM_MANIFEST_KEY", "")
    if not raw:
        return None
    return raw.encode("utf-8")


def sign_manifest(manifest: dict, key: bytes | None = None) -> dict:
    """Mutate and return ``manifest`` with a fresh signature when enabled."""
    secret = manifest_signing_key() if key is None else key
    if not secret:
        manifest.pop(SIGNATURE_FIELD, None)
        return manifest

    payload = _unsigned_payload(manifest)
    digest = _digest(payload, secret)
    manifest.clear()
    manifest.update(payload)
    manifest[SIGNATURE_FIELD] = {"alg": SIGNATURE_ALG, "value": digest}
    return manifest


def verify_manifest_signature(manifest: object, key: bytes | None = None) -> bool:
    """Return True when the manifest signature is valid or signing is disabled."""
    if not isinstance(manifest, dict):
        return False
    secret = manifest_signing_key() if key is None else key
    if not secret:
        return True
    sig = manifest.get(SIGNATURE_FIELD)
    if not isinstance(sig, dict):
        return False
    if sig.get("alg") != SIGNATURE_ALG:
        return False
    expected = _digest(_unsigned_payload(manifest), secret)
    actual = sig.get("value")
    return isinstance(actual, str) and hmac.compare_digest(expected, actual)


def atomic_write_manifest(path: Path, manifest: dict) -> None:
    """Sign ``manifest`` if configured, then write it atomically."""
    sign_manifest(manifest)
    atomic_write_json(path, manifest)


def _unsigned_payload(manifest: dict) -> dict:
    payload = deepcopy(manifest)
    payload.pop(SIGNATURE_FIELD, None)
    return payload


def _digest(payload: dict, secret: bytes) -> str:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hmac.new(secret, body, sha256).hexdigest()
