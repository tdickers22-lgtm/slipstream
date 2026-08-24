"""Lightweight LAN discovery for Slipstream peer helpers."""

from __future__ import annotations

import asyncio
import json
import socket
import time
from dataclasses import asdict, dataclass
from ipaddress import ip_address

from .auth import normalize_peer_url

DISCOVERY_PORT = 8787
DISCOVERY_QUERY = b"slipstream.discover.v1"
ADVERTISEMENT_TYPE = "slipstream.peer.v1"


@dataclass
class PeerAdvertisement:
    """A discoverable LAN peer helper candidate."""

    url: str
    name: str = ""
    requires_auth: bool = False
    source: str = ""
    observed_at: float = 0.0
    capabilities: tuple[str, ...] = ("download-relay", "upload-relay", "self-probe")


def build_advertisement(
    url: str,
    *,
    name: str = "",
    requires_auth: bool = False,
    capabilities: tuple[str, ...] = ("download-relay", "upload-relay", "self-probe"),
) -> bytes:
    """Serialize a UDP peer advertisement."""
    payload = {
        "type": ADVERTISEMENT_TYPE,
        "url": normalize_peer_url(url),
        "name": name[:255],
        "requires_auth": requires_auth,
        "capabilities": list(capabilities[:32]),
    }
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def parse_advertisement(data: bytes, source_host: str = "") -> PeerAdvertisement | None:
    """Parse and safety-check one UDP advertisement."""
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict) or raw.get("type") != ADVERTISEMENT_TYPE:
        return None
    raw_url = raw.get("url")
    if not isinstance(raw_url, str):
        return None
    try:
        url = normalize_peer_url(raw_url)
    except ValueError:
        return None
    from urllib.parse import urlparse

    host = urlparse(url).hostname or ""
    if not _looks_lan_safe(host, source_host):
        return None
    caps = raw.get("capabilities")
    if (
        not isinstance(caps, list)
        or len(caps) > 32
        or not all(isinstance(c, str) and 0 < len(c) <= 64 for c in caps)
    ):
        caps_tuple = ("download-relay", "upload-relay", "self-probe")
    else:
        caps_tuple = tuple(caps)
    return PeerAdvertisement(
        url=url,
        name=str(raw.get("name") or "")[:255],
        requires_auth=raw.get("requires_auth") is True,
        source=source_host,
        observed_at=time.time(),
        capabilities=caps_tuple,
    )


async def discover_peers(timeout_s: float = 1.0, port: int = DISCOVERY_PORT) -> list[PeerAdvertisement]:
    """Broadcast a LAN discovery query and collect peer advertisements.

    UDP broadcast is always used; when ``zeroconf`` is installed, mDNS
    ``_slipstream._tcp`` results are merged in (deduplicated by URL).
    """
    loop = asyncio.get_running_loop()
    found: dict[str, PeerAdvertisement] = {}

    class Protocol(asyncio.DatagramProtocol):
        def connection_made(self, transport: asyncio.BaseTransport) -> None:
            self.transport = transport
            transport.sendto(DISCOVERY_QUERY, ("255.255.255.255", port))  # type: ignore[attr-defined]

        def datagram_received(self, data: bytes, addr) -> None:  # noqa: ANN001
            host = str(addr[0]) if addr else ""
            adv = parse_advertisement(data, host)
            if adv is not None:
                found[adv.url] = adv

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.setblocking(False)
    sock.bind(("0.0.0.0", 0))
    transport, _ = await loop.create_datagram_endpoint(Protocol, sock=sock)
    try:
        await asyncio.sleep(max(0.05, timeout_s))
    finally:
        transport.close()
    merged: dict[str, PeerAdvertisement] = {adv.url: adv for adv in found.values()}
    from .mdns import discover_peers_mdns

    for adv in await discover_peers_mdns(timeout_s=timeout_s):
        merged.setdefault(adv.url, adv)
    return sorted(merged.values(), key=lambda adv: adv.url)


async def serve_peer_advertisements(
    url: str,
    *,
    name: str = "",
    requires_auth: bool = False,
    port: int = DISCOVERY_PORT,
) -> asyncio.DatagramTransport:
    """Start a UDP responder that advertises one helper URL."""
    loop = asyncio.get_running_loop()
    payload = build_advertisement(url, name=name, requires_auth=requires_auth)

    class Protocol(asyncio.DatagramProtocol):
        def connection_made(self, transport: asyncio.BaseTransport) -> None:
            self.transport = transport

        def datagram_received(self, data: bytes, addr) -> None:  # noqa: ANN001
            if data == DISCOVERY_QUERY:
                self.transport.sendto(payload, addr)  # type: ignore[attr-defined]

    transport, _ = await loop.create_datagram_endpoint(
        Protocol,
        local_addr=("0.0.0.0", port),
        allow_broadcast=True,
    )
    return transport


def advertisement_to_json(adv: PeerAdvertisement) -> dict:
    """Return a stable JSON shape for daemon/API responses."""
    data = asdict(adv)
    data["capabilities"] = list(adv.capabilities)
    return data


def _looks_lan_safe(host: str, source_host: str) -> bool:
    """Allow LAN/private/link-local advertisements; reject public surprises."""
    if host == "localhost":
        if not source_host:
            return True
        try:
            return ip_address(source_host).is_loopback
        except ValueError:
            return False
    if host.endswith(".local"):
        return True
    try:
        ip = ip_address(host)
    except ValueError:
        return False
    if not (ip.is_private or ip.is_loopback or ip.is_link_local):
        return False
    if not source_host:
        return True
    try:
        return ip == ip_address(source_host)
    except ValueError:
        return False
