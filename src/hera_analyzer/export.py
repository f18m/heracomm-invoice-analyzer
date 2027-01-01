"""CSV export of the views, for spreadsheets, and a copy of the archived PDFs with readable names."""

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
    "prices": "SELECT * FROM v_purchase_prices ORDER BY utility, supply_name, period_start",
    "checks": "SELECT * FROM check_results ORDER BY severity, check_name, id",
}

# what each of them holds, for people and AI agents
EXPORT_HELP = {
    "supplies": "one row per supply (meter point), with its name and the days its bills cover",
    "periods": "one row per billed period of every utility, as billed, cancelled and repeated bills included",
    "electricity-periods": "the electricity periods, with the time bands and the cost lines",
    "gas-periods": "the gas periods, with the cost lines",
    "daily": "usage and cost per supply and day",
    "weekly": "usage and cost per supply and week (week 1 starts on 1 January, week 52 ends on 31 December)",
    "yearly": "usage and cost per supply and year, with the share of the year covered",
    "prices": "what each billed period charged for the energy, gas or water itself, and its price per unit",
    "checks": "what the last consistency check found",
}


class CsvExporter:
    """Writes one of the views in EXPORTS as CSV, for spreadsheets."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        """Read from this database.

        Args:
            conn: The database connection.
        """
        self.conn = conn

    def columns(self, what: str) -> list[str]:
        """Return the column names of one view, in order.

        Args:
            what: The view's name, a key of EXPORTS.
        """
        return [col[0] for col in self.conn.execute(f"SELECT * FROM ({EXPORTS[what]}) LIMIT 0").description]

    def export(self, what: str, out: Path | None) -> int:
        """Write one view as CSV.

        Args:
            what: The view's name, a key of EXPORTS.
            out: The file to write; None for standard output.

        Returns:
            The number of rows written, header aside.
        """
        if out is None:
            return self.write(what, sys.stdout)
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", newline="", encoding="utf-8") as f:
            return self.write(what, f)

    def write(self, what: str, f: TextIO) -> int:
        """Write one view as CSV to an open text stream.

        Args:
            what: The view's name, a key of EXPORTS.
            f: The stream.

        Returns:
            The number of rows written, header aside.
        """
        cursor = self.conn.execute(EXPORTS[what])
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
PORTAL_UTILITY = {
    "ELECTRIC": "electricity",
    "ELECTRICITY": "electricity",
    "GAS": "gas",
    "WATER": "water",
    "ENVIRONMENT": "waste",
}


@dataclass(slots=True)
class PdfExport:
    """What a PDF export did.

    Attributes:
        copied: Files copied into the folder.
        unchanged: Files already in the folder with the same content.
        missing: Archive paths of the files that are gone from the archive.
    """

    copied: list[Path] = field(default_factory=list)
    unchanged: list[Path] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ArchivedPdf:
    """An archived bill and the readable name it is exported under.

    Attributes:
        document_id: The document's id.
        archive_path: Its path in the archive, relative to the data folder.
        name: The readable file name.
    """

    document_id: int
    archive_path: str
    name: str


def slug(text: str) -> str:
    """Return text reduced to lowercase letters, digits and single dashes, for file names."""
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()


class PdfExporter:
    """Copies the archived PDFs into a folder, with readable names."""

    def __init__(self, conn: sqlite3.Connection, data_root: Path) -> None:
        """Work on this database and archive.

        Args:
            conn: The database connection.
            data_root: The data folder, which the archive paths are relative to.
        """
        self.conn = conn
        self.data_root = data_root

    def names(self, source: str = "all") -> list[ArchivedPdf]:
        """Name every archived bill, oldest document first.

        The name is the issue date, the utilities and the supplies' labels (if any were set
        with `hera supplies label`), e.g. 2025-03-10_electricity-gas_casa.pdf; never a
        POD/PDR. Bills nothing could be read from take the portal's issue date and services,
        else their original file name. Names that would repeat get _2, _3, ...

        Args:
            source: all, or only the documents from this source (portal, folder).

        Returns:
            The bills with their names.
        """
        conn = self.conn
        where = "" if source == "all" else "WHERE d.source = ?"
        docs = conn.execute(
            f"SELECT d.id, d.archive_path, d.original_name FROM documents d {where} ORDER BY d.id",
            () if source == "all" else (source,),
        ).fetchall()
        names: list[ArchivedPdf] = []
        taken: set[str] = set()
        for doc_id, archive_path, original_name in docs:
            stem = self._stem(doc_id, original_name)
            name, n = f"{stem}.pdf", 1
            while name.lower() in taken:
                n += 1
                name = f"{stem}_{n}.pdf"
            taken.add(name.lower())
            names.append(ArchivedPdf(doc_id, archive_path, name))
        return names

    def _stem(self, doc_id: int, original_name: str) -> str:
        """Return the file name of one document, without the extension or a repeat counter."""
        conn = self.conn
        periods = conn.execute(
            "SELECT p.issue_date, p.utility, s.label FROM v_periods p LEFT JOIN supplies s ON s.id = p.supply_id"
            " WHERE p.document_id = ?",
            (doc_id,),
        ).fetchall()
        dates = sorted({r[0] for r in periods if r[0]})
        utilities = {r[1] for r in periods if r[1]}
        labels = sorted({slug(r[2]) for r in periods if r[2]} - {""})
        if not dates or not utilities:
            portal_bill = conn.execute(
                "SELECT id, issue_date FROM portal_bills WHERE document_id = ? ORDER BY id LIMIT 1", (doc_id,)
            ).fetchone()
            if portal_bill:
                dates = dates or ([portal_bill[1]] if portal_bill[1] else [])
                utilities = utilities or {
                    PORTAL_UTILITY.get(r[0], slug(r[0]))
                    for r in conn.execute(
                        "SELECT type FROM portal_bill_services WHERE portal_bill_id = ? AND type IS NOT NULL",
                        (portal_bill[0],),
                    )
                }
        if not dates:
            return "undated_" + (slug(Path(original_name).stem) or f"document-{doc_id}")
        ordered = [u for u in UTILITY_ORDER if u in utilities] + sorted(utilities - set(UTILITY_ORDER))
        parts = [dates[-1], "-".join(ordered) or "bill"]
        if labels:
            parts.append("-".join(labels))
        return "_".join(parts)

    def export(self, out: Path, source: str = "all") -> PdfExport:
        """Copy the archived PDFs to a folder with readable names (see `names`).

        Running it again copies only what is new: a file of the same name and content is
        left alone, and a different file already holding a name is never overwritten (the
        copy gets _2, _3...).

        Args:
            out: The folder, created if needed.
            source: all, or only the documents from this source (portal, folder).

        Returns:
            What was copied, left alone, or missing from the archive.
        """
        out.mkdir(parents=True, exist_ok=True)
        result = PdfExport()
        for pdf in self.names(source):
            src = self.data_root / pdf.archive_path
            if not src.exists():
                result.missing.append(pdf.archive_path)
                continue
            dst, n = out / pdf.name, 1
            while dst.exists() and not filecmp.cmp(src, dst, shallow=False):
                n += 1
                dst = out / f"{Path(pdf.name).stem}_{n}.pdf"
            if dst.exists():
                result.unchanged.append(dst)
            else:
                shutil.copy2(src, dst)
                result.copied.append(dst)
        return result
