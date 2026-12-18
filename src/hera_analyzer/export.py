"""CSV export of the views, for spreadsheets, and a copy of the archived PDFs with readable
names."""
from __future__ import annotations

import csv
import filecmp
import re
import shutil
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

# what `hera export csv WHAT` can write, and the query behind it
EXPORTS = {
    "supplies": "SELECT * FROM v_supplies ORDER BY utility, name",
    "periods": "SELECT * FROM v_periods ORDER BY utility, supply_name, period_start",
    "electricity-periods": "SELECT * FROM v_electricity_periods ORDER BY supply_name, period_start",
    "gas-periods": "SELECT * FROM v_gas_periods ORDER BY supply_name, period_start",
    "daily": "SELECT * FROM v_daily_usage ORDER BY utility, supply_name, day",
    "weekly": "SELECT * FROM v_weekly_usage ORDER BY utility, supply_name, year, week",
    "yearly": "SELECT * FROM v_yearly_usage ORDER BY utility, supply_name, year",
    "checks": "SELECT * FROM check_results ORDER BY severity, check_name, id",
}


def export_csv(conn: sqlite3.Connection, what: str, out: Path | None) -> int:
    """Write one view as CSV to a file, or to standard output if out is None.
    Returns the number of rows."""
    if out is None:
        return _write(conn, what, sys.stdout)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as f:
        return _write(conn, what, f)


def _write(conn: sqlite3.Connection, what: str, f: TextIO) -> int:
    cursor = conn.execute(EXPORTS[what])
    writer = csv.writer(f)
    writer.writerow(col[0] for col in cursor.description)
    rows = 0
    for row in cursor:
        writer.writerow(row)
        rows += 1
    return rows


# --- PDFs -----------------------------------------------------------------------------

SOURCES = ("all", "portal", "folder")
UTILITY_ORDER = ("electricity", "gas", "water", "waste")
PORTAL_UTILITY = {"ELECTRIC": "electricity", "ELECTRICITY": "electricity", "GAS": "gas",
                  "WATER": "water", "ENVIRONMENT": "waste"}


@dataclass
class PdfExport:
    copied: list[Path] = field(default_factory=list)
    unchanged: list[Path] = field(default_factory=list)   # already in the folder, same content
    missing: list[str] = field(default_factory=list)      # archive files that are gone


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()


def pdf_names(conn: sqlite3.Connection, source: str = "all") -> list[tuple[int, str, str]]:
    """(document id, archive path, readable file name) of every archived bill, oldest
    document first. The name is the issue date, the utilities and the supplies' labels (if
    you set any with `hera supplies label`), e.g. 2025-03-10_electricity-gas_casa.pdf; never
    a POD/PDR. Bills nothing could be read from take the portal's issue date and services,
    else their original file name. Names that would repeat get _2, _3, ..."""
    where = "" if source == "all" else "WHERE d.source = ?"
    docs = conn.execute(
        f"SELECT d.id, d.archive_path, d.original_name FROM documents d {where} ORDER BY d.id",
        () if source == "all" else (source,)).fetchall()
    names, taken = [], set()
    for doc_id, archive_path, original_name in docs:
        periods = conn.execute(
            "SELECT p.issue_date, p.utility, s.label FROM v_periods p LEFT JOIN supplies s ON s.id = p.supply_id"
            " WHERE p.document_id = ?", (doc_id,)).fetchall()
        dates = sorted({r[0] for r in periods if r[0]})
        utilities = {r[1] for r in periods if r[1]}
        labels = sorted({_slug(r[2]) for r in periods if r[2]} - {""})
        if not dates or not utilities:
            portal_bill = conn.execute(
                "SELECT id, issue_date FROM portal_bills WHERE document_id = ? ORDER BY id LIMIT 1", (doc_id,)).fetchone()
            if portal_bill:
                dates = dates or ([portal_bill[1]] if portal_bill[1] else [])
                utilities = utilities or {PORTAL_UTILITY.get(r[0], _slug(r[0])) for r in conn.execute(
                    "SELECT type FROM portal_bill_services WHERE portal_bill_id = ? AND type IS NOT NULL",
                    (portal_bill[0],))}
        if dates:
            ordered = [u for u in UTILITY_ORDER if u in utilities] + sorted(utilities - set(UTILITY_ORDER))
            parts = [dates[-1], "-".join(ordered) or "bill"]
            if labels:
                parts.append("-".join(labels))
            stem = "_".join(parts)
        else:
            stem = "undated_" + (_slug(Path(original_name).stem) or f"document-{doc_id}")
        name, n = f"{stem}.pdf", 1
        while name.lower() in taken:
            n += 1
            name = f"{stem}_{n}.pdf"
        taken.add(name.lower())
        names.append((doc_id, archive_path, name))
    return names


def export_pdfs(conn: sqlite3.Connection, data_root: Path, out: Path, source: str = "all") -> PdfExport:
    """Copy the archived PDFs to out with readable names (pdf_names). Running it again
    copies only what is new: a file of the same name and content is left alone, and a
    different file already holding a name is never overwritten (the copy gets _2, _3...)."""
    out.mkdir(parents=True, exist_ok=True)
    result = PdfExport()
    for _, archive_path, name in pdf_names(conn, source):
        src = data_root / archive_path
        if not src.exists():
            result.missing.append(archive_path)
            continue
        dst, n = out / name, 1
        while dst.exists() and not filecmp.cmp(src, dst, shallow=False):
            n += 1
            dst = out / f"{Path(name).stem}_{n}.pdf"
        if dst.exists():
            result.unchanged.append(dst)
        else:
            shutil.copy2(src, dst)
            result.copied.append(dst)
    return result
