"""Authentication token storage shared by the local daemon and its clients."""

from __future__ import annotations

import os
import secrets
import stat
from pathlib import Path
from urllib.parse import urlsplit

TOKEN_ENV = "SLIPSTREAM_DAEMON_TOKEN"
TOKEN_FILE_ENV = "SLIPSTREAM_DAEMON_TOKEN_FILE"
DEFAULT_TOKEN_FILE = Path("~/.slipstream/daemon.token").expanduser()
MIN_TOKEN_LENGTH = 32


def normalize_daemon_url(value: str) -> str:
    """Validate and canonicalize the token-bearing local daemon endpoint."""
    raw = value.strip().rstrip("/")
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("daemon URL is invalid") from exc
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
        or port is None
    ):
        raise ValueError("daemon URL must be loopback HTTP with an explicit port")
    host = f"[{parsed.hostname}]" if parsed.hostname == "::1" else parsed.hostname
    return f"http://{host}:{port}"


def daemon_token_path() -> Path:
    """Return the configured per-user daemon token path."""
    return Path(os.environ.get(TOKEN_FILE_ENV, str(DEFAULT_TOKEN_FILE))).expanduser()


def configured_daemon_token() -> str | None:
    """Read a client token without creating state.

    An explicit environment token wins.  Missing or invalid token files are
    treated as unconfigured so clients can report a normal authentication
    failure instead of crashing during startup.
    """
    environment_token = os.environ.get(TOKEN_ENV, "").strip()
    if environment_token:
        return environment_token if len(environment_token) >= MIN_TOKEN_LENGTH else None
    try:
        token = _read_token_file(daemon_token_path())
    except OSError:
        return None
    return token if len(token) >= MIN_TOKEN_LENGTH else None


def load_or_create_daemon_token() -> str:
    """Load the daemon bearer token, creating a mode-0600 file if necessary."""
    environment_token = os.environ.get(TOKEN_ENV, "").strip()
    if environment_token:
        if len(environment_token) < MIN_TOKEN_LENGTH:
            raise RuntimeError(
                f"{TOKEN_ENV} must contain at least {MIN_TOKEN_LENGTH} characters"
            )
        return environment_token

    path = daemon_token_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError as exc:
        raise RuntimeError(f"cannot secure daemon token directory {path.parent}: {exc}") from exc
    try:
        token = _read_token_file(path)
    except FileNotFoundError:
        token = secrets.token_urlsafe(32)
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(path, flags, 0o600)
        except FileExistsError:
            try:
                token = _read_token_file(path)
            except OSError as exc:
                raise RuntimeError(f"cannot read daemon token file {path}: {exc}") from exc
        except OSError as exc:
            raise RuntimeError(f"cannot create daemon token file {path}: {exc}") from exc
        else:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as token_file:
                token_file.write(token + "\n")
    except OSError as exc:
        raise RuntimeError(f"cannot read daemon token file {path}: {exc}") from exc

    if len(token) < MIN_TOKEN_LENGTH:
        raise RuntimeError(
            f"daemon token file {path} must contain at least {MIN_TOKEN_LENGTH} characters"
        )
    return token


def _read_token_file(path: Path) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"daemon token path is not a regular file: {path}")
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "r", encoding="utf-8") as token_file:
            fd = -1
            return token_file.read().strip()
    finally:
        if fd >= 0:
            os.close(fd)
