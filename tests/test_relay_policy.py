"""Secure transport policy for coordinator-provided helper relays."""

from __future__ import annotations

from slipstream.relay_policy import filter_helper_urls_for_policy


def test_public_plaintext_helpers_are_rejected_by_default(monkeypatch) -> None:
    monkeypatch.delenv("SLIPSTREAM_REQUIRE_HTTPS_HELPERS", raising=False)
    monkeypatch.delenv("SLIPSTREAM_ALLOW_INSECURE_PUBLIC_HELPERS", raising=False)
    assert filter_helper_urls_for_policy(
        [
            "https://relay.example:8001",
            "http://relay.example:8001",
            "http://127.0.0.1:8001",
            "http://192.168.1.8:8001",
            "ftp://relay.example/file",
            "https://user:secret@relay.example",
        ],
        coordinator_url="http://127.0.0.1:8000",
    ) == [
        "https://relay.example:8001",
        "http://127.0.0.1:8001",
    ]


def test_insecure_public_helpers_require_an_explicit_override(monkeypatch) -> None:
    monkeypatch.setenv("SLIPSTREAM_ALLOW_INSECURE_PUBLIC_HELPERS", "1")
    assert filter_helper_urls_for_policy(["http://relay.example:8001"]) == [
        "http://relay.example:8001"
    ]


def test_strict_https_mode_also_rejects_private_plaintext(monkeypatch) -> None:
    monkeypatch.setenv("SLIPSTREAM_REQUIRE_HTTPS_HELPERS", "1")
    monkeypatch.setenv("SLIPSTREAM_ALLOW_INSECURE_PUBLIC_HELPERS", "1")
    assert filter_helper_urls_for_policy(
        ["http://127.0.0.1:8001", "https://relay.example"],
        coordinator_url="http://127.0.0.1:8000",
    ) == ["https://relay.example"]


def test_public_coordinator_cannot_advertise_private_or_metadata_helpers(
    monkeypatch,
) -> None:
    monkeypatch.delenv("SLIPSTREAM_REQUIRE_HTTPS_HELPERS", raising=False)
    monkeypatch.delenv("SLIPSTREAM_ALLOW_INSECURE_PUBLIC_HELPERS", raising=False)
    assert filter_helper_urls_for_policy(
        [
            "http://127.0.0.1:8001",
            "http://192.168.1.8:8001",
            "http://169.254.169.254/latest/meta-data",
            "https://127.0.0.1:8443",
            "https://169.254.169.254/latest/meta-data",
        ],
        coordinator_url="https://coordinator.example",
    ) == []


def test_local_plaintext_helper_must_share_the_coordinator_host(monkeypatch) -> None:
    monkeypatch.delenv("SLIPSTREAM_REQUIRE_HTTPS_HELPERS", raising=False)
    monkeypatch.delenv("SLIPSTREAM_ALLOW_INSECURE_PUBLIC_HELPERS", raising=False)
    assert filter_helper_urls_for_policy(
        ["http://127.0.0.1:8001", "http://192.168.1.8:8001"],
        coordinator_url="http://127.0.0.1:8000",
    ) == ["http://127.0.0.1:8001"]


def test_https_coordinator_cannot_downgrade_same_public_host(monkeypatch) -> None:
    monkeypatch.delenv("SLIPSTREAM_REQUIRE_HTTPS_HELPERS", raising=False)
    monkeypatch.delenv("SLIPSTREAM_ALLOW_INSECURE_PUBLIC_HELPERS", raising=False)
    assert filter_helper_urls_for_policy(
        ["http://coordinator.example:8001"],
        coordinator_url="https://coordinator.example",
    ) == []


def test_policy_rejects_invalid_ports_and_control_characters(monkeypatch) -> None:
    monkeypatch.delenv("SLIPSTREAM_ALLOW_INSECURE_PUBLIC_HELPERS", raising=False)
    assert filter_helper_urls_for_policy(
        [
            "https://relay.example:invalid",
            "https://relay.example/path\nforged",
            " https://relay.example",
        ]
    ) == []
