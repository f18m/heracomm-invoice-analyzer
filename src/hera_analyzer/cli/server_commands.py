"""The `hera serve` and `hera notify-test` commands: web UI, scheduled sync and its notifications."""

from __future__ import annotations

import argparse
import ipaddress
import logging
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path

from hera_analyzer.cli.base import Command
from hera_analyzer.config import DataDir
from hera_analyzer.notify import (
    Notification,
    Notifier,
    NotifyError,
    NotifyEvent,
    NotifyLevel,
    parse_events,
    parse_targets,
)

EXTRA_MISSING = "error: `hera {command}` needs the server extra: pip install 'heracomm-invoice-analyzer[server]'"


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


def ui_auth_off(environ: Mapping[str, str]) -> bool:
    """Tell whether HERA_UI_AUTH turns the UI password off.

    Behind a reverse proxy that does TLS and authentication, a second password in the app
    is only in the way.

    Args:
        environ: The environment.

    Returns:
        True for HERA_UI_AUTH=off; False for "password" or unset (the default).

    Raises:
        ValueError: For any other value.
    """
    value = environ.get("HERA_UI_AUTH", "password").strip().lower() or "password"
    if value not in ("password", "off"):
        raise ValueError(f"HERA_UI_AUTH must be 'password' or 'off', not {value!r}")
    return value == "off"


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


@dataclass(frozen=True, slots=True)
class NotifySettings:
    """The notification settings of the environment.

    Attributes:
        targets: Apprise URLs, from HERA_NOTIFY_FILE (e.g. a Docker secret: they may hold
            tokens or passwords), else HERA_NOTIFY; empty for no notifications.
        events: What is notified, from HERA_NOTIFY_ON (default: all).
    """

    targets: tuple[str, ...] = field(repr=False)
    events: frozenset[NotifyEvent]

    @classmethod
    def from_environ(cls, environ: Mapping[str, str]) -> NotifySettings:
        """Read the settings.

        Args:
            environ: The environment.

        Raises:
            ValueError: If the file cannot be read or HERA_NOTIFY_ON names an unknown event.
        """
        path = environ.get("HERA_NOTIFY_FILE")
        if path:
            try:
                text = Path(path).read_text(encoding="utf-8")
            except OSError as exc:
                raise ValueError(f"cannot read HERA_NOTIFY_FILE: {exc.strerror}") from exc
        else:
            text = environ.get("HERA_NOTIFY", "")
        events = parse_events(environ["HERA_NOTIFY_ON"]) if environ.get("HERA_NOTIFY_ON") else frozenset(NotifyEvent)
        return cls(tuple(parse_targets(text)), events)

    def notifier(self) -> Notifier | None:
        """Return a notifier for the targets, or None if there are none.

        Raises:
            NotifyError: If a target is not a valid Apprise URL.
            ImportError: If the server extra (Apprise) is not installed.
        """
        if not self.targets:
            return None
        from hera_analyzer.notify import AppriseNotifier

        return AppriseNotifier(self.targets)


class ServeCommand(Command):
    """`hera serve`: the web UI, with the portal sync and inbox import run daily."""

    name = "serve"
    help = "Serve the web UI and run the sync daily (needs the server extra)."
    description = (
        "Serve a small web UI (supplies, periods, checks, reports, schedule) with a 'Sync now' "
        "button and the other hera actions (import, reparse, check, fix, report, export), and run the "
        "sync every day at --sync-at: import the inbox folder's new PDFs, then the portal sync of "
        "every account. The UI asks for the password in HERA_UI_PASSWORD_FILE or HERA_UI_PASSWORD; "
        "without one it only listens on this machine (127.0.0.1), unless HERA_UI_AUTH=off (for a "
        "reverse proxy that does the authentication)."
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
            auth_off = ui_auth_off(self.environ)
            password = None if auth_off else ui_password(self.environ)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if password is None and not auth_off and not is_loopback(args.host):
            print(
                f"error: listening on {args.host} needs a UI password: set HERA_UI_PASSWORD_FILE or HERA_UI_PASSWORD"
                " (or HERA_UI_AUTH=off behind a reverse proxy that does the authentication)",
                file=sys.stderr,
            )
            return 2
        try:
            import uvicorn

            from hera_analyzer.server.app import HeraServer, ServerConfig

            settings = NotifySettings.from_environ(self.environ)
            notifier = settings.notifier()
        except ImportError:
            print(EXTRA_MISSING.format(command="serve"), file=sys.stderr)
            return 2
        except (ValueError, NotifyError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        if auth_off:
            logging.getLogger(__name__).warning(
                "HERA_UI_AUTH=off: the web UI asks for no password; let only a reverse proxy that does the"
                " authentication reach it"
            )
        inbox = Path(args.inbox) if args.inbox else None
        config = ServerConfig(data, password, args.sync_at, inbox, notifier, settings.events)
        uvicorn.run(HeraServer(config).app(), host=args.host, port=args.port, log_level="info", server_header=False)
        return 0


class NotifyTestCommand(Command):
    """`hera notify-test`: send a test notification to the targets `hera serve` would use."""

    name = "notify-test"
    help = "Send a test notification to the HERA_NOTIFY targets (needs the server extra)."
    description = (
        "Send a test notification to the Apprise URLs in HERA_NOTIFY_FILE or HERA_NOTIFY, the "
        "ones `hera serve` notifies after a sync run, to check they work."
    )

    def __init__(self, environ: Mapping[str, str] | None = None) -> None:
        """Read the settings from this environment (default: os.environ)."""
        self.environ = os.environ if environ is None else environ

    def run(self, args: argparse.Namespace, data: DataDir) -> int:
        """Send the test notification; see Command.run."""
        try:
            settings = NotifySettings.from_environ(self.environ)
            notifier = settings.notifier()
        except ImportError:
            print(EXTRA_MISSING.format(command="notify-test"), file=sys.stderr)
            return 2
        except (ValueError, NotifyError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if notifier is None:
            print("error: no notification target: set HERA_NOTIFY_FILE or HERA_NOTIFY", file=sys.stderr)
            return 2
        events = ", ".join(sorted(settings.events)) or "nothing (HERA_NOTIFY_ON is empty)"
        body = f"If you can read this, hera's notifications work. After each sync it notifies: {events}."
        try:
            notifier.send(Notification(NotifyEvent.BILLS, "hera: test notification", body, NotifyLevel.INFO))
        except NotifyError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"Test notification sent to {len(settings.targets)} target(s).")
        return 0
