"""Regression tests for pure utility helpers."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import pytest
import slipstream.utils as utils_module

from slipstream.utils import (
    atomic_write_json,
    atomic_write_text,
    encode_header_values,
    helper_label,
    parse_headers,
    parse_size,
    redact_url,
    safe_filename,
    url_origin,
    write_file_at,
)


def test_write_file_at_portable_fallback(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "positioned.bin"
    path.write_bytes(b"........")
    fd = os.open(path, os.O_WRONLY)
    monkeypatch.setattr(utils_module, "_PWRITE", None)
    try:
        write_file_at(fd, b"data", 2)
    finally:
        os.close(fd)
    assert path.read_bytes() == b"..data.."


class TestSafeFilename:
    def test_derives_filename_from_url_path(self) -> None:
        assert safe_filename("https://example.com/path/to/file.iso") == "file.iso"

    def test_strips_leading_dots(self) -> None:
        assert safe_filename("https://example.com/.hidden") == "hidden"

    def test_falls_back_to_download_for_empty_path(self) -> None:
        assert safe_filename("https://example.com/") == "download"

    def test_falls_back_when_path_contains_null_byte(self) -> None:
        assert safe_filename("https://example.com/a\x00b") == "a_b"

    def test_rejects_path_traversal_in_result(self) -> None:
        assert safe_filename("https://example.com/...") == "download"

    def test_decodes_normal_escapes_but_rejects_encoded_separators(self) -> None:
        assert safe_filename("https://example.com/My%20File.iso") == "My File.iso"
        assert safe_filename("https://example.com/..%2Fsecret") == "download"

    def test_sanitizes_cross_platform_control_and_reserved_names(self) -> None:
        assert safe_filename("https://example.com/bad%1Bname?.bin") == "bad_name"
        assert safe_filename("https://example.com/CON.txt") == "download"

    def test_bounds_filename_to_common_filesystem_limit(self) -> None:
        name = safe_filename("https://example.com/" + "a" * 400 + ".bin")
        assert len(name.encode("utf-8")) <= 240


class TestParseSize:
    @pytest.mark.parametrize(
        "value,expected",
        [
            ("1", 1),
            ("512", 512),
            ("1k", 1024),
            ("2K", 2 * 1024),
            ("1m", 1024 * 1024),
            ("32m", 32 * 1024 * 1024),
            ("1g", 1024 * 1024 * 1024),
            ("1.5mb", int(1.5 * 1024 * 1024)),
            ("1gib", 1024 * 1024 * 1024),
        ],
    )
    def test_known_sizes(self, value: str, expected: int) -> None:
        assert parse_size(value) == expected

    def test_rejects_negative(self) -> None:
        with pytest.raises(argparse.ArgumentTypeError):
            parse_size("-1m")

    def test_rejects_zero(self) -> None:
        with pytest.raises(argparse.ArgumentTypeError):
            parse_size("0")

    def test_rejects_empty(self) -> None:
        with pytest.raises(argparse.ArgumentTypeError):
            parse_size("   ")

    def test_rejects_garbage(self) -> None:
        with pytest.raises(argparse.ArgumentTypeError):
            parse_size("xx")


class TestParseHeaders:
    def test_parses_valid_headers(self) -> None:
        result = parse_headers(["Authorization: Bearer abc", "X-Foo: bar"])
        assert result == {"Authorization": "Bearer abc", "X-Foo": "bar"}

    def test_empty_input_returns_empty_dict(self) -> None:
        assert parse_headers(None) == {}
        assert parse_headers([]) == {}

    def test_rejects_missing_colon(self) -> None:
        with pytest.raises(argparse.ArgumentTypeError):
            parse_headers(["no-colon"])

    def test_rejects_empty_name(self) -> None:
        with pytest.raises(argparse.ArgumentTypeError):
            parse_headers([": value"])

    @pytest.mark.parametrize(
        "header",
        ["Bad Name: value", "X-Test: value\r\nInjected: yes", "X-Test: bad\x00value"],
    )
    def test_rejects_invalid_or_injectable_headers(self, header: str) -> None:
        with pytest.raises(argparse.ArgumentTypeError):
            parse_headers([header])

    @pytest.mark.parametrize("reserved", ["Host", "Content-Length", "Content-Range", "Transfer-Encoding"])
    def test_rejects_slipstream_managed_headers(self, reserved: str) -> None:
        with pytest.raises(argparse.ArgumentTypeError):
            parse_headers([f"{reserved}: something"])


class TestEncodeHeaderValues:
    def test_round_trips_via_base64_json(self) -> None:
        import base64
        import json

        encoded = encode_header_values(["Authorization: Bearer x", "X-Foo: y"])
        decoded = json.loads(base64.urlsafe_b64decode(encoded.encode()).decode())
        assert decoded == ["Authorization: Bearer x", "X-Foo: y"]

    def test_empty_list(self) -> None:
        import base64
        import json

        encoded = encode_header_values([])
        assert json.loads(base64.urlsafe_b64decode(encoded.encode()).decode()) == []


class TestHelperLabel:
    def test_returns_netloc(self) -> None:
        assert helper_label("https://helper.example.com:8001/fetch") == "helper.example.com:8001"

    def test_falls_back_to_raw_url(self) -> None:
        assert helper_label("not a url") == "not a url"

    def test_does_not_expose_url_credentials(self) -> None:
        assert helper_label("https://user:secret@helper.example:8443/fetch") == (
            "helper.example:8443"
        )


def test_redact_url_removes_userinfo_query_and_fragment() -> None:
    value = "https://user:secret@example.com:8443/file?token=signed#fragment"
    assert redact_url(value) == "https://example.com:8443/file"
    assert url_origin(value) == "https://example.com:8443"


def test_atomic_write_json_does_not_follow_predictable_temp_symlink(
    tmp_path: Path,
) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("do not overwrite")
    predictable = tmp_path / "state.json.tmp"
    try:
        predictable.symlink_to(victim)
    except OSError:
        pytest.skip("symlinks are unavailable")

    output = tmp_path / "state.json"
    atomic_write_json(output, {"ok": True})

    assert victim.read_text() == "do not overwrite"
    assert predictable.is_symlink()
    assert output.read_text().strip() == '{\n  "ok": true\n}'
    assert output.stat().st_mode & 0o777 == 0o600


def test_atomic_write_text_replaces_destination_symlink_without_following_it(
    tmp_path: Path,
) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("unchanged")
    output = tmp_path / "handler.sh"
    try:
        output.symlink_to(victim)
    except OSError:
        pytest.skip("symlinks are unavailable")

    atomic_write_text(output, "#!/bin/sh\n", mode=0o755)

    assert victim.read_text() == "unchanged"
    assert not output.is_symlink()
    assert output.read_text() == "#!/bin/sh\n"
    assert output.stat().st_mode & 0o777 == 0o755
