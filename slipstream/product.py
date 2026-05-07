"""Product-facing download models used by daemon integrations and UI."""

from __future__ import annotations

from dataclasses import asdict, dataclass

DEFAULT_PRODUCT_MODEL = "turbo"


@dataclass(frozen=True)
class ProductModel:
    """Preset that maps a user-facing product choice to engine options."""

    id: str
    name: str
    summary: str
    mode: str
    planner: bool = True
    force_probe: bool = False
    max_helpers: int = 0
    badge: str = ""
    use_case: str = ""


@dataclass(frozen=True)
class EffectiveDownloadOptions:
    """Resolved engine options after product model + request overrides."""

    mode: str
    planner: bool
    force_probe: bool
    max_helpers: int


PRODUCT_MODELS: dict[str, ProductModel] = {
    "turbo": ProductModel(
        id="turbo",
        name="Turbo Auto",
        summary="Probe direct, helpers, and peers, then pick the lowest ETA plan.",
        mode="auto",
        force_probe=True,
        badge="fastest",
        use_case="Default for browser handoff and big public downloads.",
    ),
    "balanced": ProductModel(
        id="balanced",
        name="Balanced Auto",
        summary="Use the planner, but skip helper discovery when direct is already enough.",
        mode="auto",
        badge="low setup",
        use_case="Good for routine small or medium downloads.",
    ),
    "latency": ProductModel(
        id="latency",
        name="Latency First",
        summary="Prefer low-startup plans and cap helper fanout unless a relay is clearly better.",
        mode="auto",
        max_helpers=2,
        badge="snappy",
        use_case="Best when click-to-first-byte matters more than maximum throughput.",
    ),
    "relay": ProductModel(
        id="relay",
        name="Relay Fleet",
        summary="Use helper/peer lanes only and probe every candidate lane.",
        mode="helpers",
        force_probe=True,
        badge="helpers",
        use_case="Useful when direct is known to be bad or throttled.",
    ),
    "hybrid": ProductModel(
        id="hybrid",
        name="Hybrid Mesh",
        summary="Force direct plus the best helper and peer lanes into the planner.",
        mode="hybrid",
        force_probe=True,
        badge="max lanes",
        use_case="Useful for WAN experiments and multi-lane benchmarking.",
    ),
    "direct": ProductModel(
        id="direct",
        name="Direct Safe",
        summary="Bypass helpers and use the normal direct path with Slipstream resume safety.",
        mode="direct",
        force_probe=False,
        badge="fallback",
        use_case="Best for private URLs or sources you do not want relayed.",
    ),
}


def normalize_product_model(value: str | None) -> str:
    """Return a known product model id, defaulting to Turbo."""
    key = (value or DEFAULT_PRODUCT_MODEL).strip().lower()
    return key if key in PRODUCT_MODELS else DEFAULT_PRODUCT_MODEL


def product_models_payload() -> list[dict[str, object]]:
    """Serializable product model list for the daemon API and dashboard."""
    return [asdict(model) for model in PRODUCT_MODELS.values()]


def resolve_download_options(
    *,
    product_model: str | None,
    requested_mode: str,
    requested_planner: bool,
    requested_max_helpers: int,
    requested_probe_helpers: bool = False,
) -> EffectiveDownloadOptions:
    """Resolve request fields into engine options.

    Explicit non-auto modes still win over the product default. Product models
    mainly tune the default auto path used by browser handoff and the dashboard.
    """
    model = PRODUCT_MODELS[normalize_product_model(product_model)]
    mode = requested_mode if requested_mode != "auto" else model.mode
    force_probe = requested_probe_helpers or (model.force_probe and mode != "direct")
    max_helpers = requested_max_helpers if requested_max_helpers > 0 else model.max_helpers
    return EffectiveDownloadOptions(
        mode=mode,
        planner=bool(requested_planner and model.planner),
        force_probe=force_probe,
        max_helpers=max_helpers,
    )
