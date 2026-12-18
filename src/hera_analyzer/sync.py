"""Bring the bills listed by Hera's portal into the archive (`hera portal sync`).

For each account: sign in, list every customer profile's bills, and for each bill bundle
the portal lists:

- out_of_scope: it bills only services this program does not read (waste/TARI, other);
- matched: it is already imported, from a file or an earlier sync. A bundle is matched to
  an imported document with one of its POD/PDR codes and an issue date within MATCH_DAYS.
  The bill list gives no codes (podOrPdr is empty): they come from the profile's contract
  list, through the contracts each bundle names;
- downloaded: its PDF is fetched and imported like a file;
- unavailable / failed: the portal offers no PDF, or the download failed (tried again at
  the next sync).

Every bundle is recorded in portal_bills with its services and cancellation state, which
the portal can change after the fact; a cancelled bill's periods are then not counted
(view v_cancelled_periods). Nothing is ever sent to the portal but reads.
"""
from __future__ import annotations

import re
import sqlite3
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable

from hera_analyzer.config import DataDir
from hera_analyzer.importer import RunOutcome, import_file
from hera_analyzer.portal import SERVICE_UTILITY, Account, Bill, PortalClient, PortalError, contract_codes

# A portal bill and an imported document are the same bill if they share a supply code and
# their issue dates are this close. The PDF's "Data emissione" and the portal's emission
# date are mostly equal but were seen up to 5 days apart; consecutive bills of a supply are
# at least ~4 weeks apart, and the closest one wins.
MATCH_DAYS = 7
# Pause between two PDF downloads, to be gentle with the portal.
PAUSE_S = 1.0


@dataclass
class Download:
    issued: date | None
    services: tuple[str, ...]
    periods: int | None = None   # None: failed or not attempted
    message: str | None = None   # dry run: why no imported bill matched


@dataclass
class SyncReport:
    account: str
    profiles: int = 0
    listed: int = 0
    first_issued: date | None = None
    last_issued: date | None = None
    actions: Counter = field(default_factory=Counter)      # action -> number of bundles
    cancelled: Counter = field(default_factory=Counter)    # reversion state -> bundles in scope
    downloads: list[Download] = field(default_factory=list)
    planned: list[Download] = field(default_factory=list)   # dry run: what would be downloaded
    imported_documents: int = 0   # documents with at least one period
    matchable_documents: int = 0  # ...of which with a POD/PDR and an issue date
    runs: list[RunOutcome] = field(default_factory=list)


def normalize_code(code: str) -> str:
    """POD/PDR codes as printed on bills and as listed by the portal can differ in case,
    spacing and a PDR's leading zeros."""
    code = re.sub(r"\s+", "", code).upper()
    return (code.lstrip("0") or "0") if code.isdigit() else code


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _imported(conn: sqlite3.Connection) -> list[tuple[int, str, date]]:
    """(document, supply code, issue date) of every imported bill that has both."""
    rows = conn.execute(
        "SELECT DISTINCT document_id, supply_code, issue_date FROM v_periods"
        " WHERE supply_code IS NOT NULL AND issue_date IS NOT NULL"
    ).fetchall()
    return [(r["document_id"], normalize_code(r["supply_code"]), date.fromisoformat(r["issue_date"])) for r in rows]


def code_shape(code: str) -> str:
    """A code's format without its value: letters as A, digits as 9, the rest kept."""
    return re.sub(r"\d", "9", re.sub(r"[A-Za-z]", "A", code))


def no_match_reason(bill: Bill, imported: list[tuple[int, str, date]]) -> str:
    """Why find_match found nothing, in words without codes (for the dry run)."""
    if bill.issued is None:
        return "the portal gives no issue date"
    codes = {normalize_code(c) for c in bill.supply_codes}
    if not codes:
        return "the portal lists no POD/PDR for it or its contracts"
    same_supply = [abs((issued - bill.issued).days) for _, code, issued in imported if code in codes]
    if not same_supply:
        local = sorted({code_shape(code) for _, code, _ in imported})
        return (f"no imported bill has its POD/PDR; portal code looks like {'/'.join(sorted(map(code_shape, codes)))}, "
                f"imported ones like {'/'.join(local) or 'nothing'}")
    nearest = min(same_supply)
    if nearest <= MATCH_DAYS:
        return "the imported bill with its POD/PDR and date is already linked to another portal bill"
    return f"nearest imported bill with its POD/PDR is {nearest} days away"


def find_match(bill: Bill, imported: list[tuple[int, str, date]], taken: set[int]) -> int | None:
    """The imported document that is this portal bill, if any: same supply, closest issue
    date within MATCH_DAYS, not already linked to another portal bill."""
    if bill.issued is None:
        return None
    codes = {normalize_code(c) for c in bill.supply_codes}
    candidates = sorted(
        (abs((issued - bill.issued).days), document_id)
        for document_id, code, issued in imported
        if code in codes and document_id not in taken and abs((issued - bill.issued).days) <= MATCH_DAYS
    )
    return candidates[0][1] if candidates else None


def _record(conn, account: str, profile_id: str, bill: Bill, status: str, message: str | None,
            document_id: int | None) -> None:
    now = _now()
    with conn:
        conn.execute(
            "INSERT INTO portal_bills (account, profile_id, bill_id_refs, issue_date, due_date, amount_eur,"
            " supply_codes, document_type, document_available, reversion_state, status, message, document_id,"
            " first_seen, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (account, profile_id, bill_id_refs) DO UPDATE SET"
            " issue_date = excluded.issue_date, due_date = excluded.due_date, amount_eur = excluded.amount_eur,"
            " supply_codes = excluded.supply_codes, document_type = excluded.document_type,"
            " document_available = excluded.document_available, reversion_state = excluded.reversion_state,"
            " status = excluded.status, message = excluded.message, document_id = excluded.document_id,"
            " last_seen = excluded.last_seen",
            (account, profile_id, bill.ids, bill.issued and bill.issued.isoformat(), bill.due and bill.due.isoformat(),
             bill.amount, ",".join(bill.supply_codes) or None, bill.document_type,
             None if bill.document_available is None else int(bill.document_available), bill.reversion_state,
             status, message, document_id, now, now),
        )
        portal_bill_id = conn.execute(
            "SELECT id FROM portal_bills WHERE account = ? AND profile_id = ? AND bill_id_refs = ?",
            (account, profile_id, bill.ids)).fetchone()["id"]
        conn.execute("DELETE FROM portal_bill_services WHERE portal_bill_id = ?", (portal_bill_id,))
        conn.executemany(
            "INSERT INTO portal_bill_services (portal_bill_id, type, utility, bill_id_ref, amount_eur,"
            " reverser_bill_id, reverser_bill_date) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(portal_bill_id, s.type, SERVICE_UTILITY.get(s.type), s.bill_id_ref, s.amount, s.reverser_bill_id,
              s.reverser_bill_date and s.reverser_bill_date.isoformat()) for s in bill.service_lines],
        )


def _download(conn, data: DataDir, client: PortalClient, profile_id: str, bill: Bill
              ) -> tuple[str, str | None, int | None, list[RunOutcome]]:
    """Fetch and import one bundle's PDF: (status, message, document id, parser runs)."""
    try:
        content, suggested = client.bill_pdf(profile_id, bill)
    except PortalError as exc:
        return "failed", str(exc), None, []
    name = suggested or f"hera_{bill.issued.isoformat() if bill.issued else 'undated'}.pdf"
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / "bill.pdf"
        path.write_bytes(content)
        document_id, runs = import_file(conn, data, path, source="portal", name=name)
    if runs is None:  # the very same file was imported before
        return "matched", "same file as one already imported", document_id, []
    return "downloaded", None, document_id, runs


def sync_account(conn: sqlite3.Connection, data: DataDir, client: PortalClient, account: Account, *,
                 dry_run: bool = False, pause: float | None = None, sleep: Callable[[float], None] = time.sleep,
                 on_download: Callable[[Download], None] | None = None) -> SyncReport:
    """Sync one account. Sign-in and listing errors raise PortalError; a failed download is
    recorded and the sync goes on. With dry_run nothing is downloaded or written: the
    report's actions say what would happen ("download" for the bills to fetch)."""
    report = SyncReport(account.name)
    pause = PAUSE_S if pause is None else pause
    client.login(account.credentials)
    profiles = client.profiles()
    report.profiles = len(profiles)
    imported = _imported(conn)
    report.imported_documents = conn.execute("SELECT COUNT(DISTINCT document_id) FROM v_periods").fetchone()[0]
    report.matchable_documents = len({document_id for document_id, _, _ in imported})
    taken = {r[0] for r in conn.execute("SELECT DISTINCT document_id FROM portal_bills WHERE document_id IS NOT NULL")}
    downloaded_before = False

    for profile in profiles:
        profile_id = str(profile.get("id", ""))
        bills, _ = client.bills(profile_id)
        codes_by_contract = contract_codes(client.contracts(profile_id))
        for bill in bills:
            if not bill.supply_codes:
                bill = replace(bill, supply_codes=tuple(sorted(
                    {codes_by_contract[c] for c in bill.contract_ids if c in codes_by_contract})))
            report.listed += 1
            if bill.issued:
                report.first_issued = min(filter(None, [report.first_issued, bill.issued]))
                report.last_issued = max(filter(None, [report.last_issued, bill.issued]))
            known = conn.execute(
                "SELECT status, message, document_id FROM portal_bills"
                " WHERE account = ? AND profile_id = ? AND bill_id_refs = ?",
                (account.name, profile_id, bill.ids)).fetchone()
            in_scope = bool(bill.utilities) or not bill.services  # no service listed: look at the PDF
            if in_scope and bill.cancelled_utilities():
                report.cancelled[bill.reversion_state or "cancelled"] += 1

            if not in_scope:
                action, status, message, document_id = "out_of_scope", "out_of_scope", None, None
            elif known and known["document_id"] is not None:
                action, status, message, document_id = "known", known["status"], known["message"], known["document_id"]
            elif (match := find_match(bill, imported, taken)) is not None:
                action, status, message, document_id = "matched", "matched", None, match
            elif bill.document_available is False:
                action, status, message, document_id = "unavailable", "unavailable", None, None
            elif dry_run:
                action, status, message, document_id = "download", None, None, None
                report.planned.append(Download(bill.issued, bill.services,
                                               message=no_match_reason(bill, imported)))
            else:
                if downloaded_before and pause:
                    sleep(pause)
                downloaded_before = True
                status, message, document_id, runs = _download(conn, data, client, profile_id, bill)
                action = status
                report.runs.extend(runs)
                done = Download(bill.issued, bill.services,
                                sum(r.periods for r in runs) if status != "failed" else None, message)
                report.downloads.append(done)
                if on_download:
                    on_download(done)
            report.actions[action] += 1
            if document_id is not None:
                taken.add(document_id)
            if not dry_run:
                _record(conn, account.name, profile_id, bill, status, message, document_id)
    return report
