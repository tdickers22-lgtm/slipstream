"""Security and portability checks for generated desktop handoff scripts."""

from __future__ import annotations

from pathlib import Path

import pytest

from slipstream.cli import shell


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:8765",
        "http://example.test:8765",
        "http://127.0.0.1:8765/path",
        "http://user@127.0.0.1:8765",
        "http://127.0.0.1:8765?token=leak",
        "http://127.0.0.1",
    ],
)
def test_daemon_url_rejects_non_loopback_or_ambiguous_values(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv("SLIPSTREAM_DAEMON_URL", url)
    with pytest.raises(ValueError):
        shell._daemon_url()


def test_generated_posix_handler_json_encodes_untrusted_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shell, "_support_dir", lambda: tmp_path)
    monkeypatch.setattr(shell.sys, "platform", "linux")
    script = shell.write_install_scripts() / "slipstream-url-handler.sh"
    body = script.read_text()
    assert "json.dumps" in body
    assert '--data-binary "$BODY"' in body
    assert '\"url\":\"$URL\"' not in body
    assert "wl-paste --no-newline" in body
    assert "xclip -o -selection clipboard" in body
    assert script.stat().st_mode & 0o777 == 0o755


def test_ipv6_loopback_daemon_url_is_canonical(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SLIPSTREAM_DAEMON_URL", "http://[::1]:8765/")
    assert shell._daemon_url() == "http://[::1]:8765"
