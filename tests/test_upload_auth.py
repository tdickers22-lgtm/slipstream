"""Upload lane authentication behavior."""

from __future__ import annotations

from slipstream.engine.upload import _upload_request
from slipstream.models import Lane, RangeChunk


def test_upload_request_uses_lane_secret_over_global_secret() -> None:
    lane = Lane(
        kind="helper",
        label="peer",
        helper_url="http://peer.local:8001",
        auth_secret="peer-secret",
    )

    _, _, headers = _upload_request(
        lane,
        "https://receiver.example/out.bin",
        1024,
        RangeChunk(index=0, start=0, end=1023),
        "abc",
        {},
        [],
        "application/octet-stream",
        "global-secret",
        "session-id",
        "0" * 64,
    )

    assert headers["Authorization"] == "Bearer peer-secret"
