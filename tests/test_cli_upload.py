"""Upload CLI argument coverage."""

from __future__ import annotations

import pytest

from slipstream.cli.upload import build_parser


def test_upload_cli_parses_receiver_protocol_and_peer() -> None:
    args = build_parser().parse_args(
        [
            "file.bin",
            "https://uploads.example/file.bin",
            "--upload-protocol",
            "content-range",
            "--peer",
            "http://192.168.1.20:8001",
        ]
    )
    assert args.upload_protocol == "content-range"
    assert args.peer == ["http://192.168.1.20:8001"]


def test_upload_cli_rejects_conflicting_planner_switches() -> None:
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(
            [
                "file.bin",
                "https://uploads.example/file.bin",
                "--planner",
                "--no-planner",
            ]
        )
    assert exc.value.code == 2
