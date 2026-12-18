"""The `hera serve` command: web UI and scheduled sync, for a NAS or home server."""

from __future__ import annotations

import argparse
import ipaddress
import logging
import os
import sys
from collections.abc import Mapping
from datetime import time
from pathlib import Path

from hera_analyzer.cli.base import Command
from hera_analyzer.config import DataDir


def parse_time(text: str) -> time:
    """Parse a HH:MM command-line value.

    Raises:
        argparse.ArgumentTypeError: If it is not such a time.
    """
    try:
        return time.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a HH:MM time: {text!r}") from None


def is_loopback(host: str) -> bool:
    """Tell whether a listen address only accepts connections from this machine."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def ui_password(environ: Mapping[str, str]) -> str | None:
    """Read the UI password: HERA_UI_PASSWORD_FILE (e.g. a Docker secret), else HERA_UI_PASSWORD.

    Args:
        environ: The environment.

    Returns:
        The password, or None if neither is set.

    Raises:
        ValueError: If the file cannot be read or holds an empty password.
    """
    path = environ.get("HERA_UI_PASSWORD_FILE")
    if path:
        try:
            password = Path(path).read_text(encoding="utf-8").rstrip("\r\n")
        except OSError as exc:
            raise ValueError(f"cannot read HERA_UI_PASSWORD_FILE: {exc.strerror}") from exc
        if not password:
            raise ValueError("HERA_UI_PASSWORD_FILE holds an empty password")
        return password
    return environ.get("HERA_UI_PASSWORD") or None


class ServeCommand(Command):
    """`hera serve`: the web UI, with the portal sync and inbox import run daily."""

    name = "serve"
    help = "Serve the web UI and run the sync daily (needs the server extra)."
    description = (
        "Serve a small web UI (supplies, periods, checks, reports, sync runs) with a 'Sync now' "
        "button, and run the sync every day at --sync-at: import the inbox folder's new PDFs, then "
        "the portal sync of every account. The UI asks for the password in HERA_UI_PASSWORD_FILE "
        "or HERA_UI_PASSWORD; without one it only listens on this machine (127.0.0.1)."
    )

    def __init__(self, environ: Mapping[str, str] | None = None) -> None:
        """Read the settings from this environment (default: os.environ)."""
        self.environ = os.environ if environ is None else environ

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add the listen address, the schedule and the inbox; see Command.add_arguments."""
        env = self.environ
        parser.add_argument(
            "--host", default=env.get("HERA_HOST", "127.0.0.1"), help="listen address (default 127.0.0.1, $HERA_HOST)"
        )
        parser.add_argument(
            "--port", type=int, default=int(env.get("HERA_PORT", "8080")), help="listen port (default 8080, $HERA_PORT)"
        )
        parser.add_argument(
            "--sync-at",
            type=parse_time,
            default=env.get("HERA_SYNC_AT") or None,
            help="local time of the daily sync, HH:MM ($HERA_SYNC_AT); default: no daily sync",
        )
        parser.add_argument(
            "--inbox", default=env.get("HERA_INBOX") or None, help="folder imported at each sync run ($HERA_INBOX)"
        )

    def run(self, args: argparse.Namespace, data: DataDir) -> int:
        """Run the server until stopped; see Command.run."""
        try:
            password = ui_password(self.environ)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if password is None and not is_loopback(args.host):
            print(
                f"error: listening on {args.host} needs a UI password: set HERA_UI_PASSWORD_FILE or HERA_UI_PASSWORD",
                file=sys.stderr,
            )
            return 2
        try:
            import uvicorn

            from hera_analyzer.server.app import HeraServer, ServerConfig
        except ImportError:
            print(
                "error: `hera serve` needs the server extra: pip install 'heracomm-invoice-analyzer[server]'",
                file=sys.stderr,
            )
            return 2
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        config = ServerConfig(data, password, args.sync_at, Path(args.inbox) if args.inbox else None)
        uvicorn.run(HeraServer(config).app(), host=args.host, port=args.port, log_level="info", server_header=False)
        return 0
