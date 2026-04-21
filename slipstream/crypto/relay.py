"""
Application-layer encryption for relay /fetch streams.

Uses X25519 (ECDH), HKDF-SHA256, AES-256-GCM. Framed stream format (big-endian):

  u32 plain_len | 12-byte nonce | ciphertext (plain_len + 16 tag)

Each frame is independent; the helper increments a 96-bit counter in the nonce
for uniqueness within a stream.

Requires the optional ``cryptography`` package.
"""

from __future__ import annotations

import base64
import os
import struct
from typing import AsyncIterator, Optional

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import x25519
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    _CRYPTO_OK = True
except ImportError:  # pragma: no cover
    _CRYPTO_OK = False

RELAY_CRYPTO_VERSION = "v1"
HKDF_INFO = b"slipstream-relay-fetch-v1"
NONCE_LEN = 12
TAG_LEN = 16
MAX_PLAIN_FRAME = 1024 * 1024  # 1 MiB per frame cap


class RelayCryptoError(RuntimeError):
    """Raised when relay crypto is misconfigured or ciphertext is invalid."""


def crypto_available() -> bool:
    return _CRYPTO_OK


def load_helper_x25519_private() -> Optional[bytes]:
    """Load 32-byte raw X25519 private key from SLIPSTREAM_RELAY_X25519_PRIVATE_KEY (base64)."""
    raw = os.environ.get("SLIPSTREAM_RELAY_X25519_PRIVATE_KEY", "").strip()
    if not raw:
        return None
    try:
        key = base64.b64decode(raw, validate=True)
    except Exception as e:
        raise RelayCryptoError("SLIPSTREAM_RELAY_X25519_PRIVATE_KEY: invalid base64") from e
    if len(key) != 32:
        raise RelayCryptoError("SLIPSTREAM_RELAY_X25519_PRIVATE_KEY: must decode to 32 bytes")
    return key


def _x25519_pub_raw(pk: object) -> bytes:
    return pk.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )


def x25519_public_from_private(priv: bytes) -> bytes:
    if not _CRYPTO_OK:
        raise RelayCryptoError("cryptography is not installed")
    sk = x25519.X25519PrivateKey.from_private_bytes(priv)
    return _x25519_pub_raw(sk.public_key())


def x25519_derive_shared(private_key: bytes, peer_public: bytes) -> bytes:
    if not _CRYPTO_OK:
        raise RelayCryptoError("cryptography is not installed")
    if len(peer_public) != 32:
        raise RelayCryptoError("peer public key must be 32 bytes")
    sk = x25519.X25519PrivateKey.from_private_bytes(private_key)
    pk = x25519.X25519PublicKey.from_public_bytes(peer_public)
    return sk.exchange(pk)


def hkdf_aes_key(shared_secret: bytes) -> bytes:
    if not _CRYPTO_OK:
        raise RelayCryptoError("cryptography is not installed")
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=HKDF_INFO,
    )
    return hkdf.derive(shared_secret)


def health_relay_crypto_payload() -> dict:
    """Payload for GET /health ``relay_crypto`` field."""
    priv = load_helper_x25519_private()
    if not priv or not _CRYPTO_OK:
        return {"enabled": False, "version": RELAY_CRYPTO_VERSION}
    pub = x25519_public_from_private(priv)
    return {
        "enabled": True,
        "version": RELAY_CRYPTO_VERSION,
        "public_key_b64": base64.b64encode(pub).decode("ascii"),
    }


def frame_encrypt(aes_key: bytes, plaintext: bytes, counter: int) -> bytes:
    """One frame: u32 len | nonce | ciphertext."""
    if not _CRYPTO_OK:
        raise RelayCryptoError("cryptography is not installed")
    if len(plaintext) > MAX_PLAIN_FRAME:
        raise RelayCryptoError("frame too large")
    if counter < 0 or counter >= 2**96:
        raise RelayCryptoError("nonce counter overflow")
    nonce = counter.to_bytes(NONCE_LEN, "big")
    aesgcm = AESGCM(aes_key)
    ct = aesgcm.encrypt(nonce, plaintext, None)
    header = struct.pack(">I", len(plaintext)) + nonce
    return header + ct


def frame_decrypt(aes_key: bytes, frame: bytes) -> bytes:
    if not _CRYPTO_OK:
        raise RelayCryptoError("cryptography is not installed")
    if len(frame) < 4 + NONCE_LEN + TAG_LEN:
        raise RelayCryptoError("truncated frame")
    plain_len = struct.unpack(">I", frame[:4])[0]
    nonce = frame[4 : 4 + NONCE_LEN]
    ct = frame[4 + NONCE_LEN :]
    if len(ct) != plain_len + TAG_LEN:
        raise RelayCryptoError("frame length mismatch")
    aesgcm = AESGCM(aes_key)
    return aesgcm.decrypt(nonce, ct, None)


async def encrypt_upstream_chunks(
    upstream: AsyncIterator[bytes],
    aes_key: bytes,
    chunk_size: int = 64 * 1024,
) -> AsyncIterator[bytes]:
    """Encrypt raw upstream chunks into framed records."""
    counter = 0
    buf = b""
    async for piece in upstream:
        buf += piece
        while len(buf) >= chunk_size:
            chunk = buf[:chunk_size]
            buf = buf[chunk_size:]
            yield frame_encrypt(aes_key, chunk, counter)
            counter += 1
    if buf:
        yield frame_encrypt(aes_key, buf, counter)


class FrameDecryptBuffer:
    """Incremental framed-stream decryptor."""

    def __init__(self, aes_key: bytes) -> None:
        self._aes_key = aes_key
        self._buf = bytearray()

    @property
    def pending(self) -> int:
        return len(self._buf)

    def feed(self, data: bytes) -> bytes:
        self._buf.extend(data)
        out = bytearray()
        while True:
            if len(self._buf) < 4:
                break
            plain_len = struct.unpack(">I", self._buf[:4])[0]
            if plain_len > MAX_PLAIN_FRAME:
                raise RelayCryptoError("invalid plain_len in frame")
            need = 4 + NONCE_LEN + plain_len + TAG_LEN
            if len(self._buf) < need:
                break
            frame = bytes(self._buf[:need])
            del self._buf[:need]
            out.extend(frame_decrypt(self._aes_key, frame))
        return bytes(out)


async def decrypt_record_stream(
    body: AsyncIterator[bytes],
    aes_key: bytes,
    expected_plaintext: Optional[int] = None,
) -> AsyncIterator[bytes]:
    """Decrypt async byte stream of frames; optionally verify total plaintext length."""
    buf = FrameDecryptBuffer(aes_key)
    total = 0
    async for data in body:
        plain = buf.feed(data)
        if plain:
            total += len(plain)
            if expected_plaintext is not None and total > expected_plaintext:
                raise RelayCryptoError("decrypted more than Content-Length")
            yield plain
    if buf.pending:
        raise RelayCryptoError("truncated encrypted stream")
    if expected_plaintext is not None and total != expected_plaintext:
        raise RelayCryptoError("plaintext length mismatch after decrypt")


def generate_client_x25519_keypair() -> tuple[bytes, bytes]:
    """Return (private_32, public_32)."""
    if not _CRYPTO_OK:
        raise RelayCryptoError("cryptography is not installed")
    sk = x25519.X25519PrivateKey.generate()
    priv = sk.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub = _x25519_pub_raw(sk.public_key())
    return priv, pub
