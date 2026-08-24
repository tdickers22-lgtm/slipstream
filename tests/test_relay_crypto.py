"""Relay /fetch application-layer encryption (optional cryptography)."""

from __future__ import annotations

import asyncio
import base64
import os

import httpx
import pytest

pytest.importorskip("cryptography")

from slipstream.crypto.relay import (
    FrameDecryptBuffer,
    RelayCryptoError,
    decrypt_record_stream,
    encrypt_upstream_chunks,
    frame_decrypt,
    frame_encrypt,
    generate_client_x25519_keypair,
    hkdf_aes_key,
    relay_request_aad,
    x25519_derive_shared,
)
from slipstream.constants import relay_crypto_policy_from_env
from slipstream.engine.relay_fetch import RelayFetchContext
from slipstream.errors import DownloadError


async def _encrypted_records(
    payload: bytes,
    key: bytes,
    *,
    chunk_size: int = 4,
    aad_context: bytes = b"",
) -> list[bytes]:
    async def plain():
        yield payload

    return [
        record
        async for record in encrypt_upstream_chunks(
            plain(),
            key,
            chunk_size=chunk_size,
            aad_context=aad_context,
        )
    ]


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
        assert buf.finalized is True

    asyncio.run(_run())


def test_streams_under_one_key_use_disjoint_nonce_ranges():
    async def _run():
        key = os.urandom(32)
        first = await _encrypted_records(b"abcdefgh", key)
        second = await _encrypted_records(b"abcdefgh", key)

        first_nonces = [record[4:16] for record in first]
        second_nonces = [record[4:16] for record in second]

        assert set(first_nonces).isdisjoint(second_nonces)
        assert [int.from_bytes(nonce, "big") for nonce in first_nonces] == list(
            range(
                int.from_bytes(first_nonces[0], "big"),
                int.from_bytes(first_nonces[0], "big") + len(first_nonces),
            )
        )

    asyncio.run(_run())


def test_request_metadata_is_authenticated():
    async def _run():
        key = os.urandom(32)
        correct_aad = relay_request_aad(
            "https://source.example/file.bin?token=secret",
            100,
            107,
            '"strong-etag"',
            "Mon, 13 Jul 2026 00:00:00 GMT",
        )
        wrong_range_aad = relay_request_aad(
            "https://source.example/file.bin?token=secret",
            108,
            115,
            '"strong-etag"',
            "Mon, 13 Jul 2026 00:00:00 GMT",
        )
        records = await _encrypted_records(
            b"abcdefgh",
            key,
            aad_context=correct_aad,
        )

        assert (
            FrameDecryptBuffer(key, aad_context=correct_aad).feed(b"".join(records))
            == b"abcdefgh"
        )
        with pytest.raises(RelayCryptoError, match="authentication failed"):
            FrameDecryptBuffer(key, aad_context=wrong_range_aad).feed(b"".join(records))

    asyncio.run(_run())


def test_ciphertext_and_header_tampering_fail_authentication():
    async def _run():
        key = os.urandom(32)
        records = await _encrypted_records(b"abcdefgh", key)

        ciphertext_tampered = bytearray(records[0])
        ciphertext_tampered[-1] ^= 1
        with pytest.raises(RelayCryptoError, match="authentication failed"):
            FrameDecryptBuffer(key).feed(bytes(ciphertext_tampered))

        header_tampered = bytearray(records[0])
        header_tampered[15] ^= 1
        with pytest.raises(RelayCryptoError, match="authentication failed"):
            FrameDecryptBuffer(key).feed(bytes(header_tampered))

    asyncio.run(_run())


def test_duplicate_or_out_of_order_frame_is_rejected():
    async def _run():
        key = os.urandom(32)
        records = await _encrypted_records(b"abcdefgh", key)
        decryptor = FrameDecryptBuffer(key)

        assert decryptor.feed(records[0]) == b"abcd"
        with pytest.raises(RelayCryptoError, match="replayed or out-of-order"):
            decryptor.feed(records[0])

    asyncio.run(_run())


def test_complete_stream_replay_is_rejected_by_session_guard():
    async def _run():
        key = os.urandom(32)
        records = await _encrypted_records(b"abcdefgh", key)
        wire = b"".join(records)
        seen: set[bytes] = set()

        assert (
            FrameDecryptBuffer(key, seen_initial_nonces=seen).feed(wire) == b"abcdefgh"
        )
        with pytest.raises(RelayCryptoError, match="replayed encrypted stream"):
            FrameDecryptBuffer(key, seen_initial_nonces=seen).feed(wire)

    asyncio.run(_run())


def test_missing_final_frame_and_trailing_data_are_rejected():
    async def _run():
        key = os.urandom(32)
        records = await _encrypted_records(b"abcdefgh", key)

        async def truncated_wire():
            for record in records[:-1]:
                yield record

        with pytest.raises(RelayCryptoError, match="missing its final frame"):
            async for _ in decrypt_record_stream(truncated_wire(), key):
                pass

        with pytest.raises(RelayCryptoError, match="data after final"):
            FrameDecryptBuffer(key).feed(b"".join(records) + b"trailing")

    asyncio.run(_run())


def test_invalid_encrypt_chunk_size_is_rejected():
    async def _run():
        key = os.urandom(32)

        async def plain():
            yield b"payload"

        with pytest.raises(RelayCryptoError, match="chunk_size"):
            async for _ in encrypt_upstream_chunks(plain(), key, chunk_size=0):
                pass

    asyncio.run(_run())


def test_cached_helper_fetch_uses_v2_request_bound_framing(
    monkeypatch,
    tmp_path,
):
    from fastapi.testclient import TestClient

    from slipstream import helper

    helper_private, helper_public = generate_client_x25519_keypair()
    client_private, client_public = generate_client_x25519_keypair()
    monkeypatch.setenv(
        "SLIPSTREAM_RELAY_X25519_PRIVATE_KEY",
        base64.b64encode(helper_private).decode("ascii"),
    )
    payload = b"helper-v2-payload"
    data_path = tmp_path / "cached.bin"
    data_path.write_bytes(payload)
    source_url = "https://source.example/file.bin?token=secret"
    etag = '"relay-test"'
    last_modified = "Mon, 13 Jul 2026 00:00:00 GMT"
    monkeypatch.setattr(
        helper,
        "_cached_entry",
        lambda *args, **kwargs: (
            data_path,
            {
                "content_range": f"bytes 0-{len(payload) - 1}/{len(payload)}",
                "etag": etag,
                "last_modified": last_modified,
            },
        ),
    )

    async def validate_test_url(url):
        assert url == source_url

    monkeypatch.setattr(helper, "_validate_url", validate_test_url)

    response = TestClient(helper.app).get(
        "/fetch",
        params={
            "url": source_url,
            "start": 0,
            "end": len(payload) - 1,
            "size": len(payload),
            "etag": etag,
            "last_modified": last_modified,
        },
        headers={
            "X-Slipstream-Client-Pub": base64.b64encode(client_public).decode("ascii"),
            **(
                {"Authorization": f"Bearer {helper.SHARED_SECRET}"}
                if helper.SHARED_SECRET
                else {}
            ),
        },
    )

    assert response.status_code == 200, response.text
    assert response.headers["X-Slipstream-Enc"] == "v2"
    aes_key = hkdf_aes_key(x25519_derive_shared(client_private, helper_public))
    aad_context = relay_request_aad(
        source_url, 0, len(payload) - 1, etag, last_modified
    )
    decryptor = FrameDecryptBuffer(aes_key, aad_context=aad_context)
    assert decryptor.feed(response.content) == payload
    assert decryptor.finalized is True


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
        async for chunk in decrypt_record_stream(
            wire(), key, expected_plaintext=len(payload)
        ):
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
    assert payload["version"] == R.RELAY_CRYPTO_VERSION == "v2"
    assert "public_key_b64" in payload


def test_truthy_relay_crypto_setting_is_fail_closed(monkeypatch) -> None:
    monkeypatch.setenv("SLIPSTREAM_RELAY_CRYPTO", "1")
    assert relay_crypto_policy_from_env() == "required"
    monkeypatch.setenv("SLIPSTREAM_RELAY_CRYPTO", "preferred")
    assert relay_crypto_policy_from_env() == "preferred"


def test_required_relay_crypto_rejects_plaintext_only_helper() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            json={"status": "ok", "relay_crypto": {"enabled": False}},
        )

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            context = RelayFetchContext(True, required=True)
            with pytest.raises(DownloadError, match="does not advertise"):
                await context.ensure(client, "https://helper.example")

    asyncio.run(go())


def test_preferred_relay_crypto_allows_explicit_plaintext_fallback() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            json={"status": "ok", "relay_crypto": {"enabled": False}},
        )

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            context = RelayFetchContext(True, required=False)
            assert await context.ensure(client, "https://helper.example") is None

    asyncio.run(go())
