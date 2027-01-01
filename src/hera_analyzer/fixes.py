"""Repairs of the check findings that need no human decision (`hera check --fix`).

Each fix is a class with a `run` method; `Fixer` runs them all. A finding that could mean
something else than it seems (two bills Hera lists separately, a copy with a part no parser
could read) is left alone and reported. Nothing is destroyed: the PDF of a removed duplicate
moves to the data folder's removed/ folder.
"""

from __future__ import annotations

import shutil
import sqlite3
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from hera_analyzer.config import DataDir
from hera_analyzer.importer import Importer, utc_now
from hera_analyzer.models import RunStatus


@dataclass(slots=True)
class FixReport:
    """What the fixes did, one line per item, for people.

    Attributes:
        fixed: What was repaired.
        left: What looked repairable but needs a person, and why.
    """

    fixed: list[str] = field(default_factory=list)
    left: list[str] = field(default_factory=list)


class Fix(ABC):
    """One repair of the archive or the database."""

    @abstractmethod
    def run(self, report: FixReport) -> None:
        """Repair what can be, adding what was done to the report.

        Args:
            report: The report to fill in.
        """


class StaleRunsFix(Fix):
    """Read again the documents an older parser read (finding parser_outdated), as `hera reparse` does."""

    def __init__(self, importer: Importer) -> None:
        """Parse with this importer."""
        self.importer = importer

    def run(self, report: FixReport) -> None:
        """Parse the stale documents again; see Fix.run."""
        outcomes = self.importer.reparse()
        if not outcomes:
            return
        documents = len({o.document_id for o in outcomes})
        report.fixed.append(f"parser_outdated: {documents} document(s) read again by the current parsers")
        report.left.extend(
            f"{o.document} ({o.parser}): {o.message or o.status}" for o in outcomes if o.status == RunStatus.FAILED
        )


class DuplicatesFix(Fix):
    """Remove the copies of a bill imported twice from different files (finding duplicate_bill).

    The first imported copy stays: it is the one already counted, so no total changes. A copy
    is removed only when it adds nothing to the one that stays; see `_obstacle`.
    """

    def __init__(self, conn: sqlite3.Connection, data: DataDir) -> None:
        """Work on this database and archive.

        Args:
            conn: The database connection.
            data: The data folder.
        """
        self.conn = conn
        self.data = data

    def run(self, report: FixReport) -> None:
        """Remove each redundant copy; see Fix.run."""
        for copy in self.conn.execute(
            "SELECT d.id, d.original_name, d.sha256, d.archive_path,"
            "       COUNT(*) AS periods, COUNT(x.period_id) AS repeated,"
            "       COUNT(DISTINCT o.document_id) AS originals, MIN(o.document_id) AS kept_id,"
            "       SUM(x.period_id IS NOT NULL AND o.issue_date IS NOT p.issue_date) AS other_dates"
            " FROM v_periods p JOIN documents d ON d.id = p.document_id"
            " LEFT JOIN v_duplicate_periods x ON x.period_id = p.period_id"
            " LEFT JOIN v_periods o ON o.period_id = x.duplicate_of"
            " GROUP BY d.id HAVING repeated > 0 ORDER BY d.id"
        ).fetchall():
            kept = self.conn.execute("SELECT * FROM documents WHERE id = ?", (copy["kept_id"],)).fetchone()
            obstacle = self._obstacle(copy, kept)
            if obstacle:
                report.left.append(f"duplicate_bill: {copy['original_name']} not removed: {obstacle}")
                continue
            self._remove(copy, kept["id"])
            report.fixed.append(
                f"duplicate_bill: removed {copy['original_name']}, a copy of {kept['original_name']}"
                f" (its PDF is now {self._removed_path(copy)})"
            )

    def _obstacle(self, copy: sqlite3.Row, kept: sqlite3.Row) -> str | None:
        """Return why a copy cannot be removed without a person's decision, or None.

        Args:
            copy: The document with repeated periods, with the counts read by `run`.
            kept: The document that would stay.
        """
        if kept["id"] == copy["id"]:
            return "the repeated periods are in the same file"
        if copy["repeated"] < copy["periods"]:
            return "it also bills periods that no other file has"
        if copy["originals"] > 1:
            return "its periods are repeated in more than one file"
        if copy["other_dates"]:
            return "the two bills have different issue dates"
        if not (self.data.root / kept["archive_path"]).is_file():
            return f"the PDF of {kept['original_name']} is missing from the archive"
        # two bills of the portal with the same figures are two bills (e.g. one cancelled and issued again)
        linked = {
            row[0]
            for row in self.conn.execute(
                "SELECT DISTINCT document_id FROM portal_bills WHERE document_id IN (?, ?)", (copy["id"], kept["id"])
            )
        }
        if len(linked) == 2:
            return "the portal lists them as two different bills"
        # a parser that stumbled on the copy only may have missed a bill the other file does not have
        unread = self.conn.execute(
            "SELECT COUNT(*) FROM v_current_runs c WHERE c.document_id = ? AND c.status <> 'ok'"
            " AND NOT (c.status = 'not_applicable' AND c.message = 'no ' || c.parser || ' period found')"
            " AND NOT EXISTS (SELECT 1 FROM v_current_runs k WHERE k.document_id = ? AND k.parser = c.parser"
            "                 AND k.status = c.status AND k.message IS c.message)",
            (copy["id"], kept["id"]),
        ).fetchone()[0]
        return "part of it could not be read" if unread else None

    def _removed_path(self, copy: sqlite3.Row) -> str:
        """Return where the PDF of a removed copy goes, relative to the data folder."""
        return f"{self.data.removed_dir.name}/{copy['sha256']}.pdf"

    def _remove(self, copy: sqlite3.Row, kept_id: int) -> None:
        """Forget a copy and set its PDF aside; the transaction is undone if the file cannot be moved.

        The portal's bill, if the copy was its download, is linked to the kept document, so the
        next sync does not download it again.

        Args:
            copy: The document to remove.
            kept_id: The document that stays.
        """
        with self.conn:
            self.conn.execute("UPDATE portal_bills SET document_id = ? WHERE document_id = ?", (kept_id, copy["id"]))
            self.conn.execute(
                "UPDATE removed_documents SET kept_document_id = ? WHERE kept_document_id = ?", (kept_id, copy["id"])
            )
            self.conn.execute(
                "INSERT OR REPLACE INTO removed_documents (sha256, original_name, removed_at, kept_document_id)"
                " VALUES (?, ?, ?, ?)",
                (copy["sha256"], copy["original_name"], utc_now(), kept_id),
            )
            self.conn.execute("DELETE FROM documents WHERE id = ?", (copy["id"],))
            pdf = self.data.root / copy["archive_path"]
            if pdf.is_file():
                self.data.removed_dir.mkdir(exist_ok=True)
                shutil.move(pdf, self.data.root / self._removed_path(copy))


class Fixer:
    """Runs the fixes, in an order where each can use what the previous one repaired."""

    def __init__(self, conn: sqlite3.Connection, data: DataDir, fixes: list[Fix] | None = None) -> None:
        """Work on this database and archive.

        Args:
            conn: The database connection.
            data: The data folder.
            fixes: The fixes to run, in order (default: all of them).
        """
        # documents are read again first: it can reveal duplicates, or show that two bills differ
        self.fixes = [StaleRunsFix(Importer(conn, data)), DuplicatesFix(conn, data)] if fixes is None else fixes

    def run(self) -> FixReport:
        """Run every fix. The caller rebuilds the daily usage and runs the checks again.

        Returns:
            What was repaired, and what was left for a person.
        """
        report = FixReport()
        for fix in self.fixes:
            fix.run(report)
        return report
