"""Per-download relay encryption sessions for helper /fetch (optional)."""

from __future__ import annotations

import asyncio
import base64
import logging
from dataclasses import dataclass, field

import httpx

from ..constants import FETCH_TIMEOUT
from ..errors import DownloadError
from ..crypto.relay import (
    RELAY_CRYPTO_VERSION,
    RelayCryptoError,
    crypto_available,
    generate_client_x25519_keypair,
    hkdf_aes_key,
    x25519_derive_shared,
)

log = logging.getLogger("slipstream.relay_fetch")


@dataclass(frozen=True)
class RelayCryptoSession:
    """Derived AES key and client public header for one helper base URL."""

    aes_key: bytes
    client_pub_b64: str
    seen_initial_nonces: set[bytes] = field(
        default_factory=set,
        compare=False,
        repr=False,
    )


def _normalize_helper_base(helper_url: str) -> str:
    return helper_url.rstrip("/")


class RelayFetchContext:
    """Caches one ephemeral X25519 session per helper for a single download."""

    def __init__(self, enabled: bool, *, required: bool | None = None) -> None:
        self.required = enabled if required is None else required
        self.enabled = enabled and crypto_available()
        self._unavailable = enabled and not crypto_available()
        self._lock = asyncio.Lock()
        self._sessions: dict[str, RelayCryptoSession] = {}

    async def ensure(
        self, client: httpx.AsyncClient, helper_url: str | None
    ) -> RelayCryptoSession | None:
        if not self.enabled or not helper_url:
            if helper_url and self.required and self._unavailable:
                raise DownloadError(
                    "relay encryption is required but the cryptography dependency is unavailable"
                )
            return None
        base = _normalize_helper_base(helper_url)
        async with self._lock:
            if base in self._sessions:
                return self._sessions[base]
        try:
            r = await client.get(f"{base}/health", timeout=FETCH_TIMEOUT)
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError) as e:
            log.warning("relay crypto: health fetch failed for %s: %s", base, e)
            if self.required:
                raise DownloadError(
                    f"relay encryption is required but {base} negotiation failed: {e}"
                ) from e
            return None
        relay = data.get("relay_crypto") or {}
        if not relay.get("enabled"):
            if self.required:
                raise DownloadError(
                    f"relay encryption is required but {base} does not advertise it"
                )
            return None
        version = relay.get("version")
        if version != RELAY_CRYPTO_VERSION:
            log.warning(
                "relay crypto: helper %s advertises unsupported version %r",
                base,
                version,
            )
            if self.required:
                raise DownloadError(
                    f"relay encryption is required but {base} advertises version {version!r}"
                )
            return None
        pub_b64 = relay.get("public_key_b64")
        if not isinstance(pub_b64, str) or not pub_b64:
            if self.required:
                raise DownloadError(
                    f"relay encryption is required but {base} omitted its public key"
                )
            return None
        try:
            peer_pub = base64.b64decode(pub_b64, validate=True)
        except Exception:
            log.warning("relay crypto: bad public_key_b64 from %s/health", base)
            if self.required:
                raise DownloadError(
                    f"relay encryption is required but {base} returned an invalid public key"
                )
            return None
        if len(peer_pub) != 32:
            log.warning("relay crypto: helper public key must be 32 bytes")
            if self.required:
                raise DownloadError(
                    f"relay encryption is required but {base} returned a malformed public key"
                )
            return None
        try:
            priv, pub = generate_client_x25519_keypair()
            shared = x25519_derive_shared(priv, peer_pub)
            aes_key = hkdf_aes_key(shared)
            client_pub_b64 = base64.b64encode(pub).decode("ascii")
        except RelayCryptoError as e:
            log.warning("relay crypto: key agreement failed for %s: %s", base, e)
            if self.required:
                raise DownloadError(
                    f"relay encryption is required but key agreement with {base} failed: {e}"
                ) from e
            return None
        sess = RelayCryptoSession(aes_key=aes_key, client_pub_b64=client_pub_b64)
        async with self._lock:
            if base in self._sessions:
                return self._sessions[base]
            self._sessions[base] = sess
            return sess
