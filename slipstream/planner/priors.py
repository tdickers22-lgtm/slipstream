"""Persisted priors for lane performance, keyed by destination host + lane id.

A tiny EMA store so repeated transfers to the same origin from the same helper
fleet do not start planning from zero. Writes are best-effort; failure to
persist never breaks a transfer.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_ALPHA = 0.3
DEFAULT_PATH = Path(os.environ.get("SLIPSTREAM_PRIORS", "~/.slipstream/priors.json")).expanduser()


@dataclass
class PriorMetrics:
    """Recent performance signal for a (dest_host, lane_id) pair."""

    mbps: float = 0.0
    rtt_ms: float = 0.0
    trials: int = 0
    last_seen_epoch: float = 0.0


class PriorsStore:
    """Thin JSON-backed store of :class:`PriorMetrics`."""

    def __init__(self, path: Path | None = None, alpha: float = DEFAULT_ALPHA) -> None:
        self.path = Path(path) if path else DEFAULT_PATH
        self.alpha = alpha
        self._data: dict[str, PriorMetrics] = {}
        self._loaded = False

    def load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text())
        except (json.JSONDecodeError, OSError):
            return
        for key, value in raw.items():
            if isinstance(value, dict):
                self._data[key] = PriorMetrics(
                    mbps=float(value.get("mbps", 0.0)),
                    rtt_ms=float(value.get("rtt_ms", 0.0)),
                    trials=int(value.get("trials", 0)),
                    last_seen_epoch=float(value.get("last_seen_epoch", 0.0)),
                )

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            payload = {k: asdict(v) for k, v in self._data.items()}
            tmp.write_text(json.dumps(payload, indent=2, sort_keys=True))
            tmp.replace(self.path)
        except OSError:
            return

    def get(self, destination_url: str, lane_id: str) -> PriorMetrics | None:
        self.load()
        for key in _candidate_keys(destination_url, lane_id):
            prior = self._data.get(key)
            if prior is not None:
                return prior
        return None

    def update(
        self, destination_url: str, lane_id: str, mbps: float, rtt_ms: float | None
    ) -> None:
        self.load()
        key = _key(destination_url, lane_id)
        legacy_key = _legacy_key(destination_url, lane_id)
        prior = self._data.get(key)
        if prior is None and legacy_key != key:
            prior = self._data.pop(legacy_key, None)
        if prior is None:
            self._data[key] = PriorMetrics(
                mbps=mbps,
                rtt_ms=rtt_ms or 0.0,
                trials=1,
                last_seen_epoch=time.time(),
            )
            return
        self._data[key] = PriorMetrics(
            mbps=_ema(prior.mbps, mbps, self.alpha),
            rtt_ms=_ema(prior.rtt_ms, rtt_ms or prior.rtt_ms, self.alpha),
            trials=prior.trials + 1,
            last_seen_epoch=time.time(),
        )


def _key(destination_url: str, lane_id: str) -> str:
    host = _destination_host(destination_url)
    return f"{host}::{lane_id}"


def _legacy_key(destination_url: str, lane_id: str) -> str:
    host = urlparse(destination_url).netloc or destination_url
    return f"{host}::{lane_id}"


def _candidate_keys(destination_url: str, lane_id: str) -> tuple[str, ...]:
    primary = _key(destination_url, lane_id)
    legacy = _legacy_key(destination_url, lane_id)
    if legacy == primary:
        return (primary,)
    return (primary, legacy)


def _destination_host(destination_url: str) -> str:
    """Normalize cosmetic host aliases without merging distinct ports."""
    try:
        parsed = urlparse(destination_url)
    except ValueError:
        return destination_url

    host = parsed.hostname
    if not host:
        raw = parsed.netloc or destination_url
        return raw.lower().rstrip(".")

    normalized = host.lower().rstrip(".")
    if normalized.startswith("www."):
        normalized = normalized[4:]

    try:
        port = parsed.port
    except ValueError:
        port = None
    default_port = (parsed.scheme == "http" and port == 80) or (
        parsed.scheme == "https" and port == 443
    )
    if port is not None and not default_port:
        normalized = f"{normalized}:{port}"
    return normalized


def _ema(previous: float, sample: float, alpha: float) -> float:
    if previous <= 0:
        return sample
    return alpha * sample + (1 - alpha) * previous
