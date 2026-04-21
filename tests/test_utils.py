"""Regression tests for pure utility helpers."""

from __future__ import annotations

import argparse

import pytest

from slipstream.utils import (
    encode_header_values,
    helper_label,
    parse_headers,
    parse_size,
    safe_filename,
)


class TestSafeFilename:
    def test_derives_filename_from_url_path(self) -> None:
        assert safe_filename("https://example.com/path/to/file.iso") == "file.iso"

    def test_strips_leading_dots(self) -> None:
        assert safe_filename("https://example.com/.hidden") == "hidden"

    def test_falls_back_to_download_for_empty_path(self) -> None:
        assert safe_filename("https://example.com/") == "download"

    def test_falls_back_when_path_contains_null_byte(self) -> None:
        assert safe_filename("https://example.com/a\x00b") == "ab"

    def test_rejects_path_traversal_in_result(self) -> None:
        assert safe_filename("https://example.com/...") == "download"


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
