"""The `hera portal` commands: login-check and sync."""

from __future__ import annotations

import argparse
import getpass
import json
import sqlite3
import sys
from collections.abc import Iterable
from datetime import date
from pathlib import Path
from typing import Any

from hera_analyzer import portal
from hera_analyzer.cli.base import Command, Console, Subparsers, add_verbose, iso_date, open_db, refresh
from hera_analyzer.config import DataDir
from hera_analyzer.importer import Importer, RunOutcome
from hera_analyzer.sync import Download, PortalSync, SyncAction, human_size

# the order and wording of the sync summary lines
SYNC_ACTIONS = [
    (SyncAction.OUT_OF_SCOPE, "not read by this program (waste/TARI, other)"),
    (SyncAction.KNOWN, "already in the archive"),
    (SyncAction.MATCHED, "found among the imported bills"),
    (SyncAction.DOWNLOAD, "to download"),
    (SyncAction.DOWNLOADED, "downloaded and imported"),
    (SyncAction.UNAVAILABLE, "no PDF offered by the portal (asked again next time)"),
    (SyncAction.FAILED, "download failed (tried again next time)"),
]


def mask_email(email: str) -> str:
    """Return an e-mail with all but its first letter hidden, e.g. m***@example.com."""
    name, _, domain = email.partition("@")
    return f"{name[:1]}***@{domain}" if domain else "***"


def shape(value: Any) -> Any:
    """Return a record's structure without its values: field names and value types."""
    if isinstance(value, dict):
        return {k: shape(v) for k, v in value.items()}
    if isinstance(value, list):
        return [shape(value[0])] if value else []
    if isinstance(value, str):
        if value.isdigit():
            return "str:digits"
        return "str:date" if portal.portal_date(value) and value[:4].isdigit() else "str"
    return "null" if value is None else type(value).__name__


def services_text(services: Iterable[str]) -> str:
    """Return the services of a bill for people."""
    return ", ".join(services) or "no service listed"


class PortalCommand(Command):
    """Base of the `hera portal` subcommands: account selection and failure reporting."""

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add --account; see Command.add_arguments."""
        parser.add_argument("--account", help="only this account (its name in portal.toml)")

    def accounts(self, args: argparse.Namespace, data: DataDir) -> list[portal.Account]:
        """Return the accounts to use.

        They come from <data-dir>/portal.toml, else HERA_EMAIL and HERA_PASSWORD (asked for
        in a terminal); --account picks one.

        Raises:
            ValueError: With what is wrong.
            OSError: If a password file cannot be read.
        """
        config = data.root / portal.CONFIG_NAME
        if config.exists():
            accounts = portal.load_accounts(config)
        else:
            interactive = sys.stdin.isatty()
            accounts = [
                portal.Account(
                    "default",
                    portal.Credentials.from_env(
                        prompt=input if interactive else None,
                        prompt_secret=getpass.getpass if interactive else None,
                    ),
                )
            ]
        if args.account:
            accounts = [a for a in accounts if a.name == args.account]
            if not accounts:
                raise ValueError(f"no account named {args.account!r}" + ("" if config.exists() else f" (no {config})"))
        return accounts

    @staticmethod
    def failure(exc: portal.PortalError) -> int:
        """Print a portal failure and return its exit code: 3 if a login was refused, else 4."""
        sys.stdout.flush()  # keep the progress lines before the failure
        print(f"  FAILED  {exc}", file=sys.stderr)
        return 3 if isinstance(exc, portal.LoginRejectedError) else 4


class LoginCheckCommand(PortalCommand):
    """`hera portal login-check`: sign in and read the bill list, changing nothing.

    Prints counts and dates only: no names, addresses, codes or tokens.
    """

    name = "login-check"
    help = "sign in and read the bill list, changing nothing"
    description = (
        "Sign in to Hera's Servizi Online portal and read the bill list, changing nothing. "
        "Accounts come from <data-dir>/portal.toml, else HERA_EMAIL and HERA_PASSWORD (or "
        "HERA_PASSWORD_FILE), asked for when not set and this is a terminal. The output holds "
        "counts and dates only. Exit code 3 if a login is refused, 4 if the portal fails."
    )

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add --account, --since, --fields and --pdf; see Command.add_arguments."""
        super().add_arguments(parser)
        parser.add_argument(
            "--since",
            type=iso_date,
            help="ask for bills issued since this date (YYYY-MM-DD); "
            "default: what the portal returns without a date filter",
        )
        parser.add_argument(
            "--fields",
            action="store_true",
            help="also print the field names and types of the portal's records (no values)",
        )
        parser.add_argument("--pdf", metavar="DIR", help="also download the newest bill's PDF into DIR")

    def run(self, args: argparse.Namespace, data: DataDir) -> int:
        """Check every account; the exit code is the worst one's."""
        try:
            accounts = self.accounts(args, data)
        except (ValueError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        worst = 0
        for account in accounts:
            worst = max(worst, self.check(args, account, portal.PortalClient()))
        if worst == 0:
            print("Login check passed.")
        return worst

    def check(self, args: argparse.Namespace, account: portal.Account, client: portal.PortalClient) -> int:
        """Check one account and print each step.

        Args:
            args: The parsed command line.
            account: The account.
            client: The portal client.

        Returns:
            The exit code.
        """
        print(f"Signing in to Hera Servizi Online as {mask_email(account.credentials.email)} (account {account.name})")
        shapes: dict[str, Any] = {}
        try:
            client.login(account.credentials)
            validity = f" (token valid {client.expires_in // 60} min)" if client.expires_in else ""
            print(f"  ok      login{validity}")
            client.user()
            print("  ok      account")
            profiles = client.profiles()
            print(f"  ok      profiles: {len(profiles)} customer profile(s)")
            newest: tuple[str, portal.Bill] | None = None
            for number, profile in enumerate(profiles, start=1):
                profile_id = str(profile.get("id", ""))
                bills, raw = client.bills(profile_id, since=args.since)
                dates = sorted(b.issued for b in bills if b.issued)
                services = sorted({s for b in bills for s in b.services})
                span = f", issued {dates[0]} .. {dates[-1]}" if dates else ""
                kinds = f"; {', '.join(services)}" if services else ""
                print(f"  ok      bills of profile {number}: {len(bills)}{span}{kinds}")
                for bill in bills:
                    if bill.issued and (newest is None or bill.issued > (newest[1].issued or date.min)):
                        newest = (profile_id, bill)
                shapes.setdefault("profile", shape(profile))
                if bills:
                    shapes.setdefault("bill", shape(bills[0].raw))
                shapes.setdefault("bill list (without items)", shape({k: v for k, v in raw.items() if k != "list"}))
            if args.pdf:
                self._download_newest(client, newest, Path(args.pdf))
        except portal.PortalError as exc:
            return self.failure(exc)
        if args.fields:
            print("Field structure (names and types only, no values):")
            print(json.dumps(shapes, indent=2))
        return 0

    @staticmethod
    def _download_newest(client: portal.PortalClient, newest: tuple[str, portal.Bill] | None, out_dir: Path) -> None:
        """Save the newest bill's PDF into out_dir, for --pdf."""
        if newest is None:
            print("  -       bill PDF: no bill to download")
            return
        profile_id, bill = newest
        content, suggested = client.bill_pdf(profile_id, bill)
        out_dir.mkdir(parents=True, exist_ok=True)
        issued = bill.issued.isoformat() if bill.issued else "undated"
        target = out_dir / f"hera_{issued}.pdf"
        target.write_bytes(content)
        named = f", portal name {suggested!r}" if suggested else ""
        print(f"  ok      bill PDF: newest bill ({bill.issued}) saved to {target}, {len(content) // 1024} KB{named}")


class SyncCommand(PortalCommand):
    """`hera portal sync`: download the portal's new bills into the archive and import them."""

    name = "sync"
    help = "download the portal's new bills and import them"
    description = (
        "Sign in to every account, list its bills, download those not in the archive yet "
        "(electricity, gas and water; waste/TARI and other services are skipped) and import "
        "them. Bills already imported from files are recognised by POD/PDR and issue date and "
        "not downloaded again. Bills Hera cancelled are kept but not counted. Exit code 3 if "
        "a login is refused, 4 if the portal or a download fails."
    )

    def __init__(self, console: Console) -> None:
        """Print through this console."""
        self.console = console

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add --account, --dry-run and -v; see Command.add_arguments."""
        super().add_arguments(parser)
        parser.add_argument("--dry-run", action="store_true", help="say what would be downloaded; change nothing")
        add_verbose(parser)

    def run(self, args: argparse.Namespace, data: DataDir) -> int:
        """Sync every account; the exit code is the worst one's."""
        try:
            accounts = self.accounts(args, data)
        except (ValueError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        conn = open_db(data)
        importer = Importer(conn, data)
        worst, runs = 0, []
        for account in accounts:
            print(f"Account {account.name} ({mask_email(account.credentials.email)})")
            syncer = PortalSync(importer, portal.PortalClient(), on_download=self.downloaded)
            try:
                report = syncer.sync(account, dry_run=args.dry_run)
            except portal.PortalError as exc:
                worst = max(worst, self.failure(exc))
                continue
            span = f", issued {report.first_issued} .. {report.last_issued}" if report.first_issued else ""
            print(f"  {report.profiles} customer profile(s), {report.listed} bill(s) listed{span}")
            for action, label in SYNC_ACTIONS:
                if report.actions[action]:
                    print(f"  {report.actions[action]:>4}  {label}")
            for planned in sorted(report.planned, key=lambda d: d.issued or date.min):
                print(
                    f"        would download {planned.issued or 'undated'} {services_text(planned.services)}"
                    f" ({planned.message})"
                )
            if args.dry_run:
                print(
                    f"  imported bills usable for matching: {report.matchable_documents} of {report.imported_documents}"
                )
                if report.matchable_documents < report.imported_documents:
                    print(
                        "  (the others have no POD/PDR or issue date: run `hera reparse` if `hera check` "
                        "says documents were read by an older parser)"
                    )
            if report.cancelled:
                states = ", ".join(f"{n} {state}" for state, n in sorted(report.cancelled.items()))
                print(f"  cancelled by Hera: {states} (not counted)")
            if report.actions[SyncAction.FAILED]:
                worst = max(worst, 4)
            runs.extend(report.runs)
        if args.dry_run:
            print("Dry run: nothing downloaded or recorded.")
            return worst
        self._finish(conn, runs, args.verbose)
        return worst

    def _finish(self, conn: sqlite3.Connection, runs: list[RunOutcome], verbose: bool) -> None:
        """Print the parser runs of the downloads, then the checks."""
        if runs:
            self.console.runs(runs)
        self.console.findings(refresh(conn), verbose)

    @staticmethod
    def downloaded(d: Download) -> None:
        """Print one line per downloaded bill, as it happens."""
        when = d.issued or "undated"
        size = f" ({human_size(d.size_bytes)})" if d.size_bytes is not None else ""
        if d.action == SyncAction.UNAVAILABLE:
            print(f"    no PDF  {when} {services_text(d.services)}: {d.message}")
        elif d.periods is None:
            print(f"    FAILED  {when} {services_text(d.services)}: {d.message}")
        elif d.message:
            print(f"    ok      {when} {services_text(d.services)}: {d.message}{size}")
        else:
            print(f"    ok      {when} {services_text(d.services)}: {d.periods} period(s){size}")


class PortalGroup(Command):
    """`hera portal`: the group of the portal commands."""

    name = "portal"
    help = "Hera's Servizi Online portal: accounts in <data-dir>/portal.toml, else HERA_EMAIL and HERA_PASSWORD."

    def __init__(self, commands: list[PortalCommand]) -> None:
        """Group these subcommands."""
        self.commands = commands

    def register(self, subparsers: Subparsers) -> argparse.ArgumentParser:
        """Add `portal` and its subcommands; see Command.register."""
        parser = super().register(subparsers)
        group = parser.add_subparsers(dest="portal_command", required=True)
        for command in self.commands:
            command.register(group)
        return parser

    def run(self, args: argparse.Namespace, data: DataDir) -> int:
        """Never runs: argparse requires a subcommand."""
        raise NotImplementedError("a portal subcommand is required")
