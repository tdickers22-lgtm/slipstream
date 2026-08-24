"""Download CLI argument coverage."""

from __future__ import annotations

import pytest

from slipstream.cli.download import _validate, build_parser


def test_download_cli_exposes_product_models() -> None:
    args = build_parser().parse_args(
        ["https://example.com/file.bin", "--product-model", "direct"]
    )
    assert args.product_model == "direct"


def test_top_level_help_lists_all_supported_commands(capsys) -> None:
    try:
        build_parser().parse_args(["--help"])
    except SystemExit as exc:
        assert exc.code == 0
    help_text = capsys.readouterr().out
    for command in ("download", "upload", "jobs", "peers", "receipts", "shell"):
        assert command in help_text


def test_download_cli_validates_expected_sha256() -> None:
    args = build_parser().parse_args(
        ["https://example.com/file.bin", "--sha256", "AB" * 32]
    )
    assert args.sha256 == "ab" * 32


def test_download_cli_rejects_conflicting_planner_switches() -> None:
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(
            ["https://example.com/file.bin", "--planner", "--no-planner"]
        )
    assert exc.value.code == 2


def test_download_cli_rejects_invalid_url_port() -> None:
    args = build_parser().parse_args(["https://example.com:not-a-port/file.bin"])
    with pytest.raises(SystemExit) as exc:
        _validate(args)
    assert exc.value.code == 2
