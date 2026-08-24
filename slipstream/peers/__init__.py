"""LAN peer support: discover, pair, and probe local-network helpers.

A "peer" is simply a ``slipstream-helper`` running on another device in the
user's local network (or on loopback for single-machine setups). The protocol
is identical to a remote helper - a peer is distinguished by *where* it
sits, not by what it speaks - which means the user can turn any idle laptop
or Raspberry Pi into a peer by running ``slipstream-helper`` on it.

The planner treats peers specially because transfers through them involve
two serial legs: ``source -> peer`` (peer's internet) and ``peer -> target``
(LAN link to the target device). The bottleneck leg dominates, so the
effective throughput is ``min(leg_a, leg_b)`` rather than either leg alone.
"""

from .auth import PeerCredential, load_credentials, normalize_peer_url, save_credentials
from .discovery import (
    PeerAdvertisement,
    advertisement_to_json,
    build_advertisement,
    discover_peers,
    parse_advertisement,
)
from .probe import TwoLegProbe, probe_peer, probe_peer_leg_b
from .registry import PeerRegistry, load_peers_from_env

__all__ = [
    "PeerCredential",
    "PeerAdvertisement",
    "PeerRegistry",
    "TwoLegProbe",
    "advertisement_to_json",
    "build_advertisement",
    "discover_peers",
    "load_credentials",
    "load_peers_from_env",
    "normalize_peer_url",
    "parse_advertisement",
    "probe_peer",
    "probe_peer_leg_b",
    "save_credentials",
]
