from slipstream import helper
from slipstream.constants import HELPER_UPSTREAM_HINT_HEADER, HELPER_UPSTREAM_HINT_VALUE


def test_helper_upstream_hint_is_off_by_default(monkeypatch):
    monkeypatch.delenv("SLIPSTREAM_HELPER_SEND_UPSTREAM_HINT", raising=False)

    assert helper._upstream_hint_headers() == {}


def test_helper_upstream_hint_can_be_enabled(monkeypatch):
    monkeypatch.setenv("SLIPSTREAM_HELPER_SEND_UPSTREAM_HINT", "1")

    assert helper._upstream_hint_headers() == {
        HELPER_UPSTREAM_HINT_HEADER: HELPER_UPSTREAM_HINT_VALUE,
    }
