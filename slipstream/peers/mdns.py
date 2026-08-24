"""Optional mDNS (Bonjour / Avahi) discovery for LAN Slipstream helpers.

Requires the ``zeroconf`` package (``pip install slipstream-transfer[lan]`` or
``pip install zeroconf``). When unavailable, discovery falls back to UDP
broadcast only.
"""

from __future__ import annotations

import asyncio
import socket
import time
from urllib.parse import urlparse

from .auth import normalize_peer_url
from .discovery import PeerAdvertisement, _looks_lan_safe

SERVICE_TYPE = "_slipstream._tcp.local."
SERVICE_NAME_PREFIX = "slipstream peer "


def discover_mdns_sync(timeout_s: float) -> list[PeerAdvertisement]:
    """Blocking browse for ``_slipstream._tcp``; returns parsed advertisements."""
    try:
        from zeroconf import ServiceBrowser, Zeroconf
    except ImportError:
        return []

    found: dict[str, PeerAdvertisement] = {}

    class Listener:  # noqa: D401
        def __init__(self, out: dict[str, PeerAdvertisement]) -> None:
            self._out = out

        def add_service(self, zc, type_: str, name: str) -> None:  # noqa: ANN001
            info = zc.get_service_info(type_, name)
            if info is None:
                return
            props: dict[str, str] = {}
            if info.properties:
                for k, v in info.properties.items():
                    key = k.decode("utf-8", errors="replace") if isinstance(k, bytes) else str(k)
                    if isinstance(v, bytes):
                        props[key] = v.decode("utf-8", errors="replace")
                    elif v is not None:
                        props[key] = str(v)
            try:
                url = normalize_peer_url(props.get("url") or "")
            except ValueError:
                return
            parsed = urlparse(url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                return
            host = ""
            if info.addresses:
                try:
                    host = socket.inet_ntoa(info.addresses[0])
                except OSError:
                    host = ""
            if not _looks_lan_safe(parsed.hostname or "", host):
                return
            caps_raw = props.get("capabilities") or ""
            caps = tuple(c.strip() for c in caps_raw.split(",") if c.strip())
            if not caps:
                caps = ("download-relay", "upload-relay", "self-probe")
            adv = PeerAdvertisement(
                url=url,
                name=props.get("name") or name,
                requires_auth=str(props.get("requires_auth", "")).lower() in {"1", "true", "yes"},
                source=f"mdns:{host}" if host else "mdns",
                observed_at=time.time(),
                capabilities=caps,
            )
            self._out[adv.url] = adv

        def remove_service(self, zc, type_: str, name: str) -> None:  # noqa: ANN001
            pass

        def update_service(self, zc, type_: str, name: str) -> None:  # noqa: ANN001
            self.add_service(zc, type_, name)

    zc = Zeroconf()
    try:
        listener = Listener(found)
        browser = ServiceBrowser(zc, SERVICE_TYPE, listener)
        time.sleep(max(0.05, timeout_s))
        try:
            browser.cancel()
        except AttributeError:
            pass
    finally:
        zc.close()
    return list(found.values())


async def discover_peers_mdns(timeout_s: float = 1.0) -> list[PeerAdvertisement]:
    """Async wrapper around :func:`discover_mdns_sync`."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, discover_mdns_sync, timeout_s)


def register_peer_service(
    url: str,
    *,
    name: str = "",
    port: int,
    requires_auth: bool = False,
) -> tuple[object, object] | None:
    """Register an mDNS service; returns ``(zeroconf, info)`` or None."""
    try:
        from zeroconf import ServiceInfo, Zeroconf
    except ImportError:
        return None
    url = normalize_peer_url(url)
    parsed = urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    try:
        addr = socket.inet_aton(socket.gethostbyname(host))
    except OSError:
        addr = socket.inet_aton("127.0.0.1")
    props = {
        b"url": url.encode("utf-8"),
        b"name": (name or socket.gethostname()).encode("utf-8"),
        b"requires_auth": b"true" if requires_auth else b"false",
    }
    safe_name = (name or socket.gethostname()).replace(".", "-")[:40]
    service_name = f"{SERVICE_NAME_PREFIX}{safe_name}.{SERVICE_TYPE}"
    info = ServiceInfo(
        SERVICE_TYPE,
        service_name,
        addresses=[addr],
        port=port,
        properties=props,
    )
    zc = Zeroconf()
    zc.register_service(info)
    return zc, info
