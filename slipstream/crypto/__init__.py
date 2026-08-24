"""Optional cryptographic helpers (relay session encryption, etc.)."""

from .relay import (
    RELAY_CRYPTO_VERSION,
    RelayCryptoError,
    crypto_available,
    decrypt_record_stream,
    encrypt_upstream_chunks,
    frame_encrypt,
    health_relay_crypto_payload,
    hkdf_aes_key,
    load_helper_x25519_private,
    relay_request_aad,
    x25519_derive_shared,
)

__all__ = [
    "RELAY_CRYPTO_VERSION",
    "RelayCryptoError",
    "crypto_available",
    "decrypt_record_stream",
    "encrypt_upstream_chunks",
    "frame_encrypt",
    "health_relay_crypto_payload",
    "hkdf_aes_key",
    "load_helper_x25519_private",
    "relay_request_aad",
    "x25519_derive_shared",
]
