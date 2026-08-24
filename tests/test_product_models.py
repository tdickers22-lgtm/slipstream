"""Product-model presets for daemon/browser downloads."""

from __future__ import annotations

from slipstream.product import (
    DEFAULT_PRODUCT_MODEL,
    PRODUCT_MODELS,
    normalize_product_model,
    product_models_payload,
    resolve_download_options,
)


def test_product_models_expose_balanced_default_and_turbo_option() -> None:
    assert DEFAULT_PRODUCT_MODEL == "balanced"
    assert "turbo" in PRODUCT_MODELS
    payload = product_models_payload()
    assert any(model["id"] == "turbo" for model in payload)


def test_turbo_uses_setup_aware_auto_downloads() -> None:
    options = resolve_download_options(
        product_model="turbo",
        requested_mode="auto",
        requested_planner=True,
        requested_max_helpers=0,
    )

    assert options.mode == "auto"
    assert options.planner is True
    assert options.force_probe is False
    assert options.allow_fast_direct_skip is False


def test_balanced_keeps_fast_direct_skip() -> None:
    options = resolve_download_options(
        product_model="balanced",
        requested_mode="auto",
        requested_planner=True,
        requested_max_helpers=0,
    )

    assert options.mode == "auto"
    assert options.planner is True
    assert options.allow_fast_direct_skip is True


def test_explicit_probe_helpers_still_forces_helper_probe() -> None:
    options = resolve_download_options(
        product_model="turbo",
        requested_mode="auto",
        requested_planner=True,
        requested_max_helpers=0,
        requested_probe_helpers=True,
    )

    assert options.force_probe is True
    assert options.allow_fast_direct_skip is False


def test_explicit_direct_mode_wins_over_default_product_model() -> None:
    options = resolve_download_options(
        product_model="turbo",
        requested_mode="direct",
        requested_planner=True,
        requested_max_helpers=0,
    )

    assert options.mode == "direct"
    assert options.force_probe is False
    assert options.allow_fast_direct_skip is False


def test_unknown_product_model_normalizes_to_default() -> None:
    assert normalize_product_model("missing") == DEFAULT_PRODUCT_MODEL
