"""The `hera portal` commands: login-check, readings-check and sync."""

from __future__ import annotations

import argparse
import getpass
import json
import re
import sqlite3
import sys
from collections import Counter
from collections.abc import Iterable
from datetime import date
from pathlib import Path
from typing import Any

from hera_analyzer import portal
from hera_analyzer.cli.base import Command, Console, Subparsers, add_verbose, iso_date, open_db, refresh
from hera_analyzer.config import DataDir
from hera_analyzer.importer import Importer, RunOutcome
from hera_analyzer.sync import Download, PortalSync, SyncAction, human_size, readings_summary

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


# fields of a reading whose values are categories (actual/estimated, its state...), worth counting
CATEGORY_KEYS = (
    "dataType",
    "readType",
    "readingType",
    "type",
    "status",
    "channel",
    "source",
    "origin",
    "measurementState",
    "measurementStateDecod",
    "operationType",
    "operationTypeDecod",
)
# a category value is printed only when it is words: no digits, so no code, serial or reading
WORDS = re.compile(r"[^\W\d_](?:[^\W\d_]|[ /'.-]){0,39}")
# time-of-use bands (F1, F2, F3, F23...) are short codes, not personal data
BAND = re.compile(r"[A-Z]{1,2}\d{0,2}")


def word(value: object) -> str:
    """Return a value fit to print as a category, else "<other>"."""
    return value if isinstance(value, str) and WORDS.fullmatch(value) else "<other>"


def entries(data: Any) -> tuple[str | None, list[dict[str, Any]]]:
    """Return the records of an answer: the answer itself, its "list", or its first list of records.

    Returns:
        The key of the list in the answer (None for the answer itself or its "list"), and the records.
    """
    if isinstance(data, list):
        return None, [e for e in data if isinstance(e, dict)]
    if isinstance(data, dict):
        if isinstance(data.get("list"), list):
            return None, entries(data["list"])[1]
        for key, value in data.items():
            if isinstance(value, list) and value and isinstance(value[0], dict):
                return (key if not re.search(r"\d{4}", key) else "<code>"), entries(value)[1]
    return None, []


def describe(answer: Any) -> str:
    """Describe an answer with counts only (see summarize)."""
    key, records = entries(answer)
    if isinstance(answer, dict) and "list" not in answer:
        fields = f"a record of {len(answer)} field(s)"
        return f"{fields}; list {key}: {summarize(records)}" if key else fields
    return summarize(records) if records else "no entries"


def summarize(records: list[dict[str, Any]]) -> str:
    """Describe records with counts only: how many, the years their dates cover, their categories.

    Args:
        records: The records of one answer.

    Returns:
        E.g. "34 entries; measurementDate 2019..2026 (2019:4, ...); readType: EFFETTIVA 20".
    """
    parts = [f"{len(records)} entr{'y' if len(records) == 1 else 'ies'}"]
    years: dict[str, Counter[int]] = {}
    for record in records:
        for key, value in record.items():
            if "date" in key.lower() and (day := portal.portal_date(value)):
                years.setdefault(key, Counter())[day.year] += 1
    if years:
        key, counts = max(years.items(), key=lambda kv: sum(kv[1].values()))
        per_year = ", ".join(f"{y}:{n}" for y, n in sorted(counts.items()))
        parts.append(f"{key} {min(counts)}..{max(counts)} ({per_year})")
    for key in CATEGORY_KEYS:
        values = Counter(word(r[key]) for r in records if r.get(key) not in (None, ""))
        if values:
            parts.append(f"{key}: " + ", ".join(f"{v} {n}" for v, n in values.most_common()))
    bands = Counter(
        b["type"] if isinstance(b.get("type"), str) and BAND.fullmatch(b["type"]) else "<other>"
        for r in records
        for b in r.get("bands") or []
        if isinstance(b, dict)
    )
    if bands:
        parts.append("bands: " + ", ".join(f"{v} {n}" for v, n in sorted(bands.items())))
    return "; ".join(parts)


def has_list(answer: Any) -> bool:
    """Return whether an answer is a list of records, or holds one under "list"."""
    return isinstance(answer, list) or (isinstance(answer, dict) and "list" in answer)


# a media type fit to print: "application/json", "application/vnd.ms-excel"...
MEDIA_TYPE = re.compile(r"[a-z]+/[a-z0-9.+-]{1,60}")


def probe_text(probe: portal.Probe) -> str:
    """Describe a successful probe with counts only (see describe), and how its pages were read."""
    if probe.answer is None:
        media = probe.content_type if MEDIA_TYPE.fullmatch(probe.content_type) else "<other>"
        return f"not JSON ({media}, {human_size(probe.size)})" if probe.size else "empty answer"
    text = describe(probe.answer)
    if probe.pages > 1:
        text += f"; {probe.pages} pages"
    if probe.more:
        text += "; more pages not read"
    return text


def safe_shape(value: Any) -> Any:
    """Return shape(value), with any key holding 4 or more digits in a row (a code, a date) as "<code>"."""
    if isinstance(value, dict):
        return {("<code>" if re.search(r"\d{4}", k) else k): safe_shape(v) for k, v in value.items()}
    if isinstance(value, list):
        return [safe_shape(value[0])] if value else []
    return shape(value)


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


class ReadingsCheckCommand(PortalCommand):
    """`hera portal readings-check`: read each contract's usage and meter readings, changing nothing.

    It looks at endpoints this program does not use yet, to learn what they give before
    importing from them. Prints counts, years and categories only: no codes, serials,
    readings or names.
    """

    name = "readings-check"
    help = "read each contract's usage and meter readings, changing nothing (counts only)"
    description = (
        "Sign in to Hera's Servizi Online portal and, for every supply contract, read its details, "
        "its usage history and its meter readings from every source the portal has (turbobilling, "
        "the reading archive and its Excel export, each meter's last reading), with GET requests "
        "only; never the one that sends a self-reading. Prints, per request, the HTTP status, the "
        "number of entries, the years their dates cover and the counts of their categories "
        "(actual or estimated...): no codes, serials, readings or names. Exit code 3 if a login is "
        "refused, 4 if the portal fails before the contracts are read."
    )

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add --account and --fields; see Command.add_arguments."""
        super().add_arguments(parser)
        parser.add_argument(
            "--fields",
            action="store_true",
            help="also print the field names and types of each answer (no values)",
        )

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
            print("Readings check done.")
        return worst

    def check(self, args: argparse.Namespace, account: portal.Account, client: portal.PortalClient) -> int:
        """Read one account's contracts and print what each request gave.

        Args:
            args: The parsed command line.
            account: The account.
            client: The portal client.

        Returns:
            The exit code.
        """
        print(f"Signing in to Hera Servizi Online as {mask_email(account.credentials.email)} (account {account.name})")
        # the field structure of each step and service, from its first answer with entries if any
        shapes: dict[str, Any] = {}
        empty: set[str] = set()
        try:
            client.login(account.credentials)
            profiles = client.profiles()
            print(f"  ok      login; {len(profiles)} customer profile(s)")
            number = 0
            for profile in profiles:
                profile_id = str(profile.get("id", ""))
                for contract in client.contracts(profile_id):
                    number += 1
                    service = word(contract.get("serviceType"))
                    print(f"  contract {number}: {service}, {word(contract.get('status'))}")
                    shapes.setdefault(f"contract list entry ({service})", safe_shape(contract))
                    for request in portal.reading_requests(profile_id, contract):
                        probe = client.probe(request)
                        if probe.status != 200:
                            print(f"    -       {request.step}: HTTP {probe.status}")
                            continue
                        print(f"    ok      {request.step}: {probe_text(probe)}")
                        key = f"{request.step} ({service})"
                        if probe.answer is not None and (key not in shapes or key in empty):
                            shapes[key] = safe_shape(probe.answer)
                            if not entries(probe.answer)[1] and has_list(probe.answer):
                                empty.add(key)
                            else:
                                empty.discard(key)
            if not number:
                print("  -       no supply contract")
        except portal.PortalError as exc:
            return self.failure(exc)
        if args.fields:
            print("Field structure (names and types only, no values):")
            print(json.dumps(shapes, indent=2))
        return 0


class SyncCommand(PortalCommand):
    """`hera portal sync`: download the portal's new bills into the archive and import them."""

    name = "sync"
    help = "download the portal's new bills and import them"
    description = (
        "Sign in to every account, list its bills, download those not in the archive yet "
        "(electricity, gas and water; waste/TARI and other services are skipped) and import "
        "them. Bills already imported from files are recognised by POD/PDR and issue date and "
        "not downloaded again. Bills Hera cancelled are kept but not counted. Then read each "
        "supply's meter readings and usage history, which fill the days no bill covers "
        "(--no-readings skips them; a failure there is reported but does not change the exit "
        "code). Exit code 3 if a login is refused, 4 if the portal or a download fails."
    )

    def __init__(self, console: Console) -> None:
        """Print through this console."""
        self.console = console

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add --account, --dry-run and -v; see Command.add_arguments."""
        super().add_arguments(parser)
        parser.add_argument("--dry-run", action="store_true", help="say what would be downloaded; change nothing")
        parser.add_argument(
            "--no-readings",
            action="store_true",
            help="do not read the meter readings and usage history (they fill the days no bill covers)",
        )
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
                report = syncer.sync(account, dry_run=args.dry_run, readings=not args.no_readings)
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
            if not args.no_readings:
                print(f"  readings: {readings_summary(report, args.dry_run)}")
                for error in report.reading_errors:
                    print(f"    not read  {error}")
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
