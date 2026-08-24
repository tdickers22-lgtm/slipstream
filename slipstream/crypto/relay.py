"""
Application-layer encryption for relay /fetch streams.

Uses X25519 (ECDH), HKDF-SHA256, AES-256-GCM. Version 2 framed stream format
(big-endian):

  u32 plain_len | 12-byte nonce | ciphertext (plain_len + 16 tag)

Every response starts at a random 96-bit nonce and increments it for each
record.  The frame header and canonical request metadata are authenticated as
AES-GCM additional data.  A zero-length final record authenticates the end of
the stream; data after it or a stream without it is invalid.

Requires the optional ``cryptography`` package.
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import struct
from typing import AsyncIterator, Optional

try:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import x25519
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    _CRYPTO_OK = True
except ImportError:  # pragma: no cover
    _CRYPTO_OK = False

RELAY_CRYPTO_VERSION = "v2"
HKDF_INFO = b"slipstream-relay-fetch-v2"
FRAME_AAD_LABEL = b"slipstream-relay-fetch-v2-frame\x00"
REQUEST_AAD_LABEL = b"slipstream-relay-fetch-v2-request\x00"
NONCE_LEN = 12
TAG_LEN = 16
MAX_PLAIN_FRAME = 1024 * 1024  # 1 MiB per frame cap
MAX_NONCE = 2 ** (NONCE_LEN * 8) - 1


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
        raise RelayCryptoError(
            "SLIPSTREAM_RELAY_X25519_PRIVATE_KEY: invalid base64"
        ) from e
    if len(key) != 32:
        raise RelayCryptoError(
            "SLIPSTREAM_RELAY_X25519_PRIVATE_KEY: must decode to 32 bytes"
        )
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


def relay_request_aad(
    source_url: str,
    start: int,
    end: int,
    etag: str | None = None,
    last_modified: str | None = None,
) -> bytes:
    """Return canonical request metadata for relay-frame authentication.

    The URL is hashed rather than placed on the wire a second time.  Length
    prefixes and explicit ``None`` markers make each field unambiguous.
    Both the helper and downloader compute this value from the request they
    already possess.
    """
    if start < 0 or end < start:
        raise RelayCryptoError("invalid relay request range")

    digest = hashlib.sha256()
    digest.update(REQUEST_AAD_LABEL)
    fields: tuple[str | None, ...] = (
        source_url,
        str(start),
        str(end),
        etag,
        last_modified,
    )
    for value in fields:
        if value is None:
            digest.update(b"\x00")
            continue
        raw = value.encode("utf-8")
        digest.update(b"\x01")
        digest.update(struct.pack(">Q", len(raw)))
        digest.update(raw)
    return digest.digest()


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


def _frame_aad(aad_context: bytes, header: bytes) -> bytes:
    """Bind the protocol, request context, and complete frame header."""
    context_digest = hashlib.sha256(aad_context).digest()
    return FRAME_AAD_LABEL + context_digest + header


def frame_encrypt(
    aes_key: bytes,
    plaintext: bytes,
    counter: int,
    *,
    initial_nonce: bytes | None = None,
    aad_context: bytes = b"",
) -> bytes:
    """Encrypt one record as ``u32 len | nonce | ciphertext``.

    ``initial_nonce`` identifies a response stream.  Callers encrypting more
    than one record must reuse the same random initial nonce and increment the
    counter.  Standalone callers get a fresh random nonce by default.
    """
    if not _CRYPTO_OK:
        raise RelayCryptoError("cryptography is not installed")
    if len(plaintext) > MAX_PLAIN_FRAME:
        raise RelayCryptoError("frame too large")
    if counter < 0 or counter > MAX_NONCE:
        raise RelayCryptoError("nonce counter overflow")
    if initial_nonce is None:
        initial_nonce = secrets.token_bytes(NONCE_LEN)
    if len(initial_nonce) != NONCE_LEN:
        raise RelayCryptoError(f"initial nonce must be {NONCE_LEN} bytes")
    nonce_value = int.from_bytes(initial_nonce, "big") + counter
    if nonce_value > MAX_NONCE:
        raise RelayCryptoError("nonce counter overflow")
    nonce = nonce_value.to_bytes(NONCE_LEN, "big")
    header = struct.pack(">I", len(plaintext)) + nonce
    aesgcm = AESGCM(aes_key)
    ct = aesgcm.encrypt(nonce, plaintext, _frame_aad(aad_context, header))
    return header + ct


def frame_decrypt(aes_key: bytes, frame: bytes, *, aad_context: bytes = b"") -> bytes:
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
    try:
        return aesgcm.decrypt(
            nonce,
            ct,
            _frame_aad(aad_context, frame[: 4 + NONCE_LEN]),
        )
    except InvalidTag as e:
        raise RelayCryptoError("frame authentication failed") from e


async def encrypt_upstream_chunks(
    upstream: AsyncIterator[bytes],
    aes_key: bytes,
    chunk_size: int = 64 * 1024,
    *,
    aad_context: bytes = b"",
) -> AsyncIterator[bytes]:
    """Encrypt upstream bytes and finish with an authenticated empty record."""
    if chunk_size <= 0 or chunk_size > MAX_PLAIN_FRAME:
        raise RelayCryptoError(
            f"chunk_size must be between 1 and {MAX_PLAIN_FRAME} bytes"
        )
    initial_nonce = secrets.token_bytes(NONCE_LEN)
    counter = 0
    buf = b""
    async for piece in upstream:
        if not piece:
            continue
        buf += piece
        while len(buf) >= chunk_size:
            chunk = buf[:chunk_size]
            buf = buf[chunk_size:]
            yield frame_encrypt(
                aes_key,
                chunk,
                counter,
                initial_nonce=initial_nonce,
                aad_context=aad_context,
            )
            counter += 1
    if buf:
        yield frame_encrypt(
            aes_key,
            buf,
            counter,
            initial_nonce=initial_nonce,
            aad_context=aad_context,
        )
        counter += 1
    # A zero-length record is the authenticated end marker.  It prevents a
    # stream truncated exactly on a frame boundary from looking complete.
    yield frame_encrypt(
        aes_key,
        b"",
        counter,
        initial_nonce=initial_nonce,
        aad_context=aad_context,
    )


class FrameDecryptBuffer:
    """Incremental framed-stream decryptor."""

    def __init__(
        self,
        aes_key: bytes,
        *,
        aad_context: bytes = b"",
        seen_initial_nonces: set[bytes] | None = None,
    ) -> None:
        self._aes_key = aes_key
        self._aad_context = aad_context
        self._seen_initial_nonces = seen_initial_nonces
        self._buf = bytearray()
        self._expected_nonce: int | None = None
        self._finalized = False

    @property
    def pending(self) -> int:
        return len(self._buf)

    @property
    def finalized(self) -> bool:
        return self._finalized

    def feed(self, data: bytes) -> bytes:
        if self._finalized and data:
            raise RelayCryptoError("data after final encrypted frame")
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
            nonce = frame[4 : 4 + NONCE_LEN]
            nonce_value = int.from_bytes(nonce, "big")
            first_frame = self._expected_nonce is None
            if first_frame:
                if (
                    self._seen_initial_nonces is not None
                    and nonce in self._seen_initial_nonces
                ):
                    raise RelayCryptoError("replayed encrypted stream")
            elif nonce_value != self._expected_nonce:
                raise RelayCryptoError("replayed or out-of-order encrypted frame")

            plaintext = frame_decrypt(
                self._aes_key,
                frame,
                aad_context=self._aad_context,
            )
            if first_frame and self._seen_initial_nonces is not None:
                self._seen_initial_nonces.add(nonce)
            if nonce_value == MAX_NONCE and plain_len:
                raise RelayCryptoError("nonce counter overflow")
            self._expected_nonce = nonce_value + 1

            if plain_len == 0:
                self._finalized = True
                if self._buf:
                    raise RelayCryptoError("data after final encrypted frame")
                break
            out.extend(plaintext)
        return bytes(out)


async def decrypt_record_stream(
    body: AsyncIterator[bytes],
    aes_key: bytes,
    expected_plaintext: Optional[int] = None,
    *,
    aad_context: bytes = b"",
    seen_initial_nonces: set[bytes] | None = None,
) -> AsyncIterator[bytes]:
    """Decrypt async byte stream of frames; optionally verify total plaintext length."""
    if expected_plaintext is not None and expected_plaintext < 0:
        raise RelayCryptoError("expected plaintext length cannot be negative")
    buf = FrameDecryptBuffer(
        aes_key,
        aad_context=aad_context,
        seen_initial_nonces=seen_initial_nonces,
    )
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
    if not buf.finalized:
        raise RelayCryptoError("encrypted stream is missing its final frame")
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
