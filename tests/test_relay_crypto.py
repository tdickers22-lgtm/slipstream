"""Relay /fetch application-layer encryption (optional cryptography)."""

from __future__ import annotations

import asyncio
import base64
import os

import pytest

pytest.importorskip("cryptography")

from slipstream.crypto.relay import (
    FrameDecryptBuffer,
    decrypt_record_stream,
    encrypt_upstream_chunks,
    frame_decrypt,
    frame_encrypt,
    generate_client_x25519_keypair,
    hkdf_aes_key,
    x25519_derive_shared,
)


def test_frame_encrypt_decrypt_roundtrip():
    key = os.urandom(32)
    plain = b"hello slipstream"
    frame = frame_encrypt(key, plain, 0)
    assert frame_decrypt(key, frame) == plain


def test_ecdh_symmetric_key():
    ca, pa = generate_client_x25519_keypair()
    cb, pb = generate_client_x25519_keypair()
    k1 = hkdf_aes_key(x25519_derive_shared(ca, pb))
    k2 = hkdf_aes_key(x25519_derive_shared(cb, pa))
    assert k1 == k2


def test_encrypt_upstream_decrypt_stream():
    async def _run():
        key = os.urandom(32)

        async def plain():
            yield b"part-a-"
            yield b"part-b"

        cipher = b""
        async for rec in encrypt_upstream_chunks(plain(), key, chunk_size=4):
            cipher += rec

        buf = FrameDecryptBuffer(key)
        got = buf.feed(cipher)
        assert got == b"part-a-part-b"
        assert buf.pending == 0

    asyncio.run(_run())


def test_decrypt_record_stream_roundtrip():
    async def _run():
        key = os.urandom(32)
        payload = b"x" * 5000

        async def plain():
            yield payload

        cipher = b""
        async for rec in encrypt_upstream_chunks(plain(), key, chunk_size=900):
            cipher += rec

        async def wire():
            yield cipher

        out = b""
        async for chunk in decrypt_record_stream(wire(), key, expected_plaintext=len(payload)):
            out += chunk
        assert out == payload

    asyncio.run(_run())


def test_helper_health_relay_payload(monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import x25519

    from slipstream.crypto import relay as R

    sk = x25519.X25519PrivateKey.generate()
    raw = sk.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    b64 = base64.b64encode(raw).decode("ascii")
    monkeypatch.setenv("SLIPSTREAM_RELAY_X25519_PRIVATE_KEY", b64)
    payload = R.health_relay_crypto_payload()
    assert payload["enabled"] is True
    assert payload["version"] == R.RELAY_CRYPTO_VERSION
    assert "public_key_b64" in payload
