"""Download CLI argument coverage."""

from __future__ import annotations

from slipstream.cli.download import build_parser


def test_download_cli_exposes_product_models() -> None:
    args = build_parser().parse_args(
        ["https://example.com/file.bin", "--product-model", "direct"]
    )
    assert args.product_model == "direct"
