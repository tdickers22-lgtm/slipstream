"""Argparse entrypoints for the Slipstream CLI."""

from .download import main
from .upload import upload_cli_main

__all__ = ["main", "upload_cli_main"]
