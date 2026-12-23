"""Bring the bills listed by Hera's portal into the archive (`hera portal sync`).

For each account: sign in, list every customer profile's bills, and for each bill bundle
the portal lists:

- out_of_scope: it bills only services this program does not read (waste/TARI, other);
- matched: it is already imported, from a file or an earlier sync. A bundle is matched to
  an imported document with one of its POD/PDR codes and an issue date within MATCH_DAYS.
  The bill list gives no codes (podOrPdr is empty): they come from the profile's contract
  list, through the contracts each bundle names;
- downloaded: its PDF is fetched and imported like a file;
- unavailable: the portal offers no PDF, or refuses it when asked (HTTP 400/404/410: Hera
  does so for older bills). A refused PDF is asked for again at each sync, but
  it does not make the sync fail;
- failed: the download or the import failed (tried again at the next sync).

Every bundle is recorded in portal_bills with its services and cancellation state, which
the portal can change after the fact; a cancelled bill's periods are then not counted
(view v_cancelled_periods).

Then, unless turned off, each supply contract's meter readings and usage history are read
and stored under the supply its POD/PDR (or water contract) matches (readings.py): they fill
the days no bill covers. A failure there is reported but does not fail the sync, since the
bills are what matters. Nothing is ever sent to the portal but reads.
"""

from __future__ import annotations

import re
import sqlite3
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from hera_analyzer.importer import Importer, RunOutcome, utc_now
from hera_analyzer.models import DocumentSource
from hera_analyzer.portal import (
    SERVICE_UTILITY,
    Account,
    Bill,
    PdfRefusedError,
    PortalClient,
    PortalError,
    contract_codes,
)
from hera_analyzer.readings import ReadingStore

# A portal bill and an imported document are the same bill if they share a supply code and
# their issue dates are this close. The PDF's "Data emissione" and the portal's emission
# date are mostly equal but were seen up to 5 days apart; consecutive bills of a supply are
# at least ~4 weeks apart, and the closest one wins.
MATCH_DAYS = 7
# Pause between two PDF downloads, to be gentle with the portal.
PAUSE_S = 1.0


class SyncAction(StrEnum):
    """What the sync did with one portal bill; also its status in portal_bills, but for KNOWN and DOWNLOAD."""

    OUT_OF_SCOPE = "out_of_scope"
    KNOWN = "known"
    MATCHED = "matched"
    DOWNLOAD = "download"
    DOWNLOADED = "downloaded"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"


def human_size(size: float) -> str:
    """Format a byte count for people.

    Args:
        size: The bytes, e.g. 1234567.

    Returns:
        E.g. "1.2 MB"; plain bytes below 1 KB ("512 B").
    """
    if size < 1000:
        return f"{size:.0f} B"
    for unit in ("KB", "MB"):
        size /= 1000
        if size < 1000:
            return f"{size:.1f} {unit}"
    return f"{size / 1000:.1f} GB"


@dataclass(frozen=True, slots=True)
class Download:
    """A bill downloaded, or to download in a dry run.

    Attributes:
        issued: The bill's issue date.
        services: The service types billed.
        periods: Billed periods read from it; None when it failed or was not attempted.
        message: Why it failed or was refused; in a dry run, why no imported bill matched.
        size_bytes: The PDF's size; None when it failed or was not attempted.
        seconds: How long the download took; None when it was not attempted.
        action: What came of it: DOWNLOADED, MATCHED (the same file was imported before),
            UNAVAILABLE (the portal refused the PDF) or FAILED; DOWNLOAD in a dry run.
    """

    issued: date | None
    services: tuple[str, ...]
    periods: int | None = None
    message: str | None = None
    size_bytes: int | None = None
    seconds: float | None = None
    action: SyncAction = SyncAction.DOWNLOAD


class SyncObserver(Protocol):
    """Follows a sync as it goes, e.g. to show its progress."""

    def bills_listed(self, count: int) -> None:
        """Note that a customer profile listed this many bills."""

    def bill_checked(self) -> None:
        """Note that one listed bill was handled (known, matched, downloaded...)."""

    def bill_downloaded(self, download: Download) -> None:
        """Note one download: done, refused by the portal, or failed."""


@dataclass(slots=True)
class SyncReport:
    """What the sync of one account did.

    Attributes:
        account: The account's name.
        profiles: Customer profiles read.
        listed: Bills listed by the portal.
        first_issued: Issue date of the oldest bill listed.
        last_issued: Issue date of the newest bill listed.
        actions: Number of bills per action taken.
        cancelled: Number of in-scope bills per cancellation state.
        downloads: The bills downloaded.
        planned: In a dry run, the bills that would be downloaded.
        imported_documents: Imported documents with at least one period.
        matchable_documents: Those of them with a supply code and an issue date.
        runs: The parser runs on the downloaded bills.
        readings: Meter readings listed by the portal for the matched contracts.
        new_readings: Those not stored before (0 in a dry run).
        usage_entries: Usage history entries listed for the matched contracts.
        new_usage: Those not stored before (0 in a dry run).
        unmatched_contracts: Contracts (electricity, gas, water) whose codes match no supply,
            so their readings were not read: import one of their bills first.
        reading_errors: Why reading the readings of some contracts failed, for people.
    """

    account: str
    profiles: int = 0
    listed: int = 0
    first_issued: date | None = None
    last_issued: date | None = None
    actions: Counter[str] = field(default_factory=Counter)
    cancelled: Counter[str] = field(default_factory=Counter)
    downloads: list[Download] = field(default_factory=list)
    planned: list[Download] = field(default_factory=list)
    imported_documents: int = 0
    matchable_documents: int = 0
    runs: list[RunOutcome] = field(default_factory=list)
    readings: int = 0
    new_readings: int = 0
    usage_entries: int = 0
    new_usage: int = 0
    unmatched_contracts: int = 0
    reading_errors: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ImportedBill:
    """An imported bill as the matcher sees it.

    Attributes:
        document_id: The document's id.
        code: One of its supply codes, normalized.
        issued: Its issue date.
    """

    document_id: int
    code: str
    issued: date


@dataclass(frozen=True, slots=True)
class Outcome:
    """What happened to one portal bill: the action, and what portal_bills records.

    Attributes:
        action: The action taken.
        status: The status recorded; None in a dry run.
        message: The message recorded.
        document_id: The document the portal bill is linked to.
    """

    action: SyncAction
    status: str | None
    message: str | None = None
    document_id: int | None = None


def readings_summary(report: SyncReport, dry_run: bool = False) -> str:
    """Describe the readings part of a sync for people.

    Args:
        report: The sync's report.
        dry_run: Whether it was a dry run (nothing stored).

    Returns:
        E.g. "96 meter reading(s) (3 new), 77 usage entries (1 new)".
    """
    entries = f"{report.usage_entries} usage entr{'y' if report.usage_entries == 1 else 'ies'}"
    if dry_run:
        text = f"{report.readings} meter reading(s), {entries} listed (not stored in a dry run)"
    else:
        text = f"{report.readings} meter reading(s) ({report.new_readings} new), {entries} ({report.new_usage} new)"
    if report.unmatched_contracts:
        text += (
            f"; {report.unmatched_contracts} contract(s) match no supply yet (their readings are read"
            " once one of their bills is imported)"
        )
    return text


def normalize_code(code: str) -> str:
    """Normalize a POD/PDR code for comparison.

    Codes as printed on bills and as listed by the portal can differ in case, spacing and a
    PDR's leading zeros.

    Args:
        code: The code.

    Returns:
        The code without spaces, in uppercase, without leading zeros if all digits.
    """
    code = re.sub(r"\s+", "", code).upper()
    return (code.lstrip("0") or "0") if code.isdigit() else code


def code_shape(code: str) -> str:
    """Return a code's format without its value: letters as A, digits as 9, the rest kept."""
    return re.sub(r"\d", "9", re.sub(r"[A-Za-z]", "A", code))


class BillMatcher:
    """Finds the imported document that is a given portal bill."""

    def __init__(self, imported: list[ImportedBill], taken: set[int] | None = None) -> None:
        """Match against these imported bills.

        Args:
            imported: The imported bills with a supply code and an issue date.
            taken: Documents already linked to a portal bill, never matched again.
        """
        self.imported = imported
        self.taken = set() if taken is None else taken

    def find(self, bill: Bill) -> int | None:
        """Return the imported document that is this portal bill, if any.

        It is the one of the same supply with the closest issue date within MATCH_DAYS, not
        already linked to another portal bill.

        Args:
            bill: The portal bill, with its supply codes.

        Returns:
            The document's id, or None.
        """
        if bill.issued is None:
            return None
        codes = {normalize_code(c) for c in bill.supply_codes}
        candidates = sorted(
            (abs((b.issued - bill.issued).days), b.document_id)
            for b in self.imported
            if b.code in codes and b.document_id not in self.taken and abs((b.issued - bill.issued).days) <= MATCH_DAYS
        )
        return candidates[0][1] if candidates else None

    def take(self, document_id: int) -> None:
        """Mark a document as linked to a portal bill."""
        self.taken.add(document_id)

    def no_match_reason(self, bill: Bill) -> str:
        """Say why `find` found nothing, in words without codes (for the dry run)."""
        if bill.issued is None:
            return "the portal gives no issue date"
        codes = {normalize_code(c) for c in bill.supply_codes}
        if not codes:
            return "the portal lists no POD/PDR for it or its contracts"
        same_supply = [abs((b.issued - bill.issued).days) for b in self.imported if b.code in codes]
        if not same_supply:
            local = sorted({code_shape(b.code) for b in self.imported})
            return (
                f"no imported bill has its POD/PDR; portal code looks like {'/'.join(sorted(map(code_shape, codes)))}, "
                f"imported ones like {'/'.join(local) or 'nothing'}"
            )
        nearest = min(same_supply)
        if nearest <= MATCH_DAYS:
            return "the imported bill with its POD/PDR and date is already linked to another portal bill"
        return f"nearest imported bill with its POD/PDR is {nearest} days away"


class PortalBillStore:
    """Owns the portal_bills and portal_bill_services tables, and reads what the matcher needs."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        """Work on this database.

        Args:
            conn: The database connection.
        """
        self.conn = conn

    def imported_bills(self) -> list[ImportedBill]:
        """Return every imported bill that has a supply code and an issue date."""
        rows = self.conn.execute(
            "SELECT DISTINCT document_id, supply_code, issue_date FROM v_periods"
            " WHERE supply_code IS NOT NULL AND issue_date IS NOT NULL"
        ).fetchall()
        return [
            ImportedBill(r["document_id"], normalize_code(r["supply_code"]), date.fromisoformat(r["issue_date"]))
            for r in rows
        ]

    def imported_documents(self) -> int:
        """Return the number of imported documents with at least one period."""
        count: int = self.conn.execute("SELECT COUNT(DISTINCT document_id) FROM v_periods").fetchone()[0]
        return count

    def linked_documents(self) -> set[int]:
        """Return the documents already linked to a portal bill."""
        return {
            r[0]
            for r in self.conn.execute("SELECT DISTINCT document_id FROM portal_bills WHERE document_id IS NOT NULL")
        }

    def known(self, account: str, profile_id: str, bill: Bill) -> sqlite3.Row | None:
        """Return the recorded status, message and document of a portal bill, if recorded."""
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT status, message, document_id FROM portal_bills"
            " WHERE account = ? AND profile_id = ? AND bill_id_refs = ?",
            (account, profile_id, bill.ids),
        ).fetchone()
        return row

    def record(self, account: str, profile_id: str, bill: Bill, outcome: Outcome) -> None:
        """Record a portal bill, its services and what the sync did with it.

        Args:
            account: The account's name.
            profile_id: The customer profile's id.
            bill: The portal bill.
            outcome: What the sync did.
        """
        now = utc_now()
        with self.conn:
            self.conn.execute(
                "INSERT INTO portal_bills (account, profile_id, bill_id_refs, issue_date, due_date, amount_eur,"
                " supply_codes, document_type, document_available, reversion_state, status, message, document_id,"
                " first_seen, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (account, profile_id, bill_id_refs) DO UPDATE SET"
                " issue_date = excluded.issue_date, due_date = excluded.due_date, amount_eur = excluded.amount_eur,"
                " supply_codes = excluded.supply_codes, document_type = excluded.document_type,"
                " document_available = excluded.document_available, reversion_state = excluded.reversion_state,"
                " status = excluded.status, message = excluded.message, document_id = excluded.document_id,"
                " last_seen = excluded.last_seen",
                (
                    account,
                    profile_id,
                    bill.ids,
                    bill.issued and bill.issued.isoformat(),
                    bill.due and bill.due.isoformat(),
                    bill.amount,
                    ",".join(bill.supply_codes) or None,
                    bill.document_type,
                    None if bill.document_available is None else int(bill.document_available),
                    bill.reversion_state,
                    outcome.status,
                    outcome.message,
                    outcome.document_id,
                    now,
                    now,
                ),
            )
            portal_bill_id = self.conn.execute(
                "SELECT id FROM portal_bills WHERE account = ? AND profile_id = ? AND bill_id_refs = ?",
                (account, profile_id, bill.ids),
            ).fetchone()["id"]
            self.conn.execute("DELETE FROM portal_bill_services WHERE portal_bill_id = ?", (portal_bill_id,))
            self.conn.executemany(
                "INSERT INTO portal_bill_services (portal_bill_id, type, utility, bill_id_ref, amount_eur,"
                " reverser_bill_id, reverser_bill_date) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        portal_bill_id,
                        s.type,
                        SERVICE_UTILITY.get(s.type),
                        s.bill_id_ref,
                        s.amount,
                        s.reverser_bill_id,
                        s.reverser_bill_date and s.reverser_bill_date.isoformat(),
                    )
                    for s in bill.service_lines
                ],
            )


class PortalSync:
    """Brings the bills of portal accounts into the archive (`hera portal sync`)."""

    def __init__(
        self,
        importer: Importer,
        client: PortalClient,
        *,
        pause: float | None = None,
        sleep: Callable[[float], None] = time.sleep,
        on_download: Callable[[Download], None] | None = None,
        observer: SyncObserver | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Sync through this client into this importer's database.

        Args:
            importer: Imports the downloaded PDFs; its connection holds the portal tables.
            client: The portal client.
            pause: Seconds between two downloads (default: PAUSE_S).
            sleep: Waits; tests pass a fake.
            on_download: Called after each download, e.g. to print progress.
            observer: Told about each listing, bill and download, e.g. for a progress bar.
            clock: Times the downloads; tests pass a fake.
        """
        self.importer = importer
        self.client = client
        self.store = PortalBillStore(importer.conn)
        self.readings = ReadingStore(importer.conn)
        self.pause = PAUSE_S if pause is None else pause
        self.sleep = sleep
        self.on_download = on_download
        self.observer = observer
        self.clock = clock
        self._downloaded_before = False

    def sync(self, account: Account, *, dry_run: bool = False, readings: bool = True) -> SyncReport:
        """Sync one account.

        A failed download is recorded and the sync goes on. With dry_run nothing is
        downloaded or written: the report's actions say what would happen ("download" for
        the bills to fetch), and the readings are read and counted but not stored.

        Args:
            account: The account.
            dry_run: Only say what would be done.
            readings: Also read the contracts' meter readings and usage history.

        Returns:
            What was done.

        Raises:
            PortalError: If signing in or listing the bills fails.
        """
        report = SyncReport(account.name)
        client = self.client
        self._downloaded_before = False
        client.login(account.credentials)
        profiles = client.profiles()
        report.profiles = len(profiles)
        imported = self.store.imported_bills()
        report.imported_documents = self.store.imported_documents()
        report.matchable_documents = len({b.document_id for b in imported})
        matcher = BillMatcher(imported, self.store.linked_documents())

        for profile in profiles:
            profile_id = str(profile.get("id", ""))
            bills, _ = client.bills(profile_id)
            if self.observer:
                self.observer.bills_listed(len(bills))
            contracts = client.contracts(profile_id)
            codes_by_contract = contract_codes(contracts)
            for listed in bills:
                bill = listed
                if not bill.supply_codes:
                    bill = replace(
                        bill,
                        supply_codes=tuple(
                            sorted({code for c in bill.contract_ids for code in codes_by_contract.get(c, ())})
                        ),
                    )
                report.listed += 1
                if bill.issued:
                    report.first_issued = min(filter(None, [report.first_issued, bill.issued]))
                    report.last_issued = max(filter(None, [report.last_issued, bill.issued]))
                outcome = self._handle(account, profile_id, bill, matcher, report, dry_run)
                report.actions[outcome.action] += 1
                if outcome.document_id is not None:
                    matcher.take(outcome.document_id)
                if not dry_run:
                    self.store.record(account.name, profile_id, bill, outcome)
                if self.observer:
                    self.observer.bill_checked()
            if readings:
                self._readings(profile_id, contracts, codes_by_contract, report, dry_run)
        return report

    def _readings(
        self,
        profile_id: str,
        contracts: list[dict[str, Any]],
        codes_by_contract: dict[str, tuple[str, ...]],
        report: SyncReport,
        dry_run: bool,
    ) -> None:
        """Read and store the meter readings and usage history of a profile's contracts.

        Bills are imported before, so a contract whose first bill was just downloaded
        already has its supply.
        """
        supplies: dict[tuple[str, str], int] = {}
        for known_id, known_utility, code in self.readings.supplies():
            supplies.setdefault((known_utility, normalize_code(code)), known_id)
        for contract in contracts:
            utility = SERVICE_UTILITY.get(str(contract.get("serviceType") or "").upper())
            if utility is None or contract.get("id") in (None, ""):
                continue
            codes = codes_by_contract.get(str(contract["id"]).strip(), ())
            supply_id = next((supplies[k] for c in codes if (k := (utility, normalize_code(c))) in supplies), None)
            if supply_id is None:
                report.unmatched_contracts += 1
                continue
            try:
                data = self.client.readings(profile_id, contract)
            except PortalError as exc:
                report.reading_errors.append(f"{utility} readings: {exc}")
                continue
            if dry_run:
                report.readings += len(data.readings)
                report.usage_entries += len(data.usage)
                continue
            saved = self.readings.save(supply_id, data)
            report.readings += saved.readings
            report.new_readings += saved.new_readings
            report.usage_entries += saved.usage
            report.new_usage += saved.new_usage

    def _handle(
        self, account: Account, profile_id: str, bill: Bill, matcher: BillMatcher, report: SyncReport, dry_run: bool
    ) -> Outcome:
        """Decide what to do with one portal bill, and do it."""
        known = self.store.known(account.name, profile_id, bill)
        in_scope = bool(bill.utilities) or not bill.services  # no service listed: look at the PDF
        if in_scope and bill.cancelled_utilities():
            report.cancelled[bill.reversion_state or "cancelled"] += 1

        if not in_scope:
            return Outcome(SyncAction.OUT_OF_SCOPE, SyncAction.OUT_OF_SCOPE)
        if known and known["document_id"] is not None:
            return Outcome(SyncAction.KNOWN, known["status"], known["message"], known["document_id"])
        if (match := matcher.find(bill)) is not None:
            return Outcome(SyncAction.MATCHED, SyncAction.MATCHED, None, match)
        if bill.document_available is False:
            return Outcome(SyncAction.UNAVAILABLE, SyncAction.UNAVAILABLE)
        if dry_run:
            report.planned.append(Download(bill.issued, bill.services, message=matcher.no_match_reason(bill)))
            return Outcome(SyncAction.DOWNLOAD, None)
        if self._downloaded_before and self.pause:
            self.sleep(self.pause)
        self._downloaded_before = True
        started = self.clock()
        outcome, runs, size = self._download(profile_id, bill)
        report.runs.extend(runs)
        done = Download(
            bill.issued,
            bill.services,
            sum(r.periods for r in runs) if size is not None else None,
            outcome.message,
            size,
            self.clock() - started,
            outcome.action,
        )
        report.downloads.append(done)
        if self.on_download:
            self.on_download(done)
        if self.observer:
            self.observer.bill_downloaded(done)
        return outcome

    def _download(self, profile_id: str, bill: Bill) -> tuple[Outcome, list[RunOutcome], int | None]:
        """Fetch and import one bundle's PDF.

        Returns:
            The outcome, the parser runs on the PDF, and the PDF's size (None if the download failed).
        """
        try:
            content, suggested = self.client.bill_pdf(profile_id, bill)
        except PdfRefusedError as exc:
            return Outcome(SyncAction.UNAVAILABLE, SyncAction.UNAVAILABLE, f"the portal refused it: {exc}"), [], None
        except PortalError as exc:
            return Outcome(SyncAction.FAILED, SyncAction.FAILED, str(exc)), [], None
        name = suggested or f"hera_{bill.issued.isoformat() if bill.issued else 'undated'}.pdf"
        if not name.lower().endswith(".pdf"):
            name += ".pdf"
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "bill.pdf"
            path.write_bytes(content)
            document_id, runs = self.importer.import_file(path, source=DocumentSource.PORTAL, name=name)
        if runs is None:  # the very same file was imported before
            outcome = Outcome(SyncAction.MATCHED, SyncAction.MATCHED, "same file as one already imported", document_id)
            return outcome, [], len(content)
        return Outcome(SyncAction.DOWNLOADED, SyncAction.DOWNLOADED, None, document_id), runs, len(content)
