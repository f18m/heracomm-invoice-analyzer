"""What the web UI can do besides syncing: the `hera` commands that change the archive, and the exports.

Every action that writes holds the sync job's lock (SyncJob.exclusive), so it never runs
at the same time as a sync or another action. Each opens its own database connection.
"""

from __future__ import annotations

import csv
import io
import shutil
import sqlite3
import tempfile
import zipfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from hera_analyzer.analysis import DailyUsage
from hera_analyzer.checks import Checker, Finding
from hera_analyzer.config import DataDir
from hera_analyzer.db import Database
from hera_analyzer.export import EXPORTS, CsvExporter, PdfExporter
from hera_analyzer.fixes import Fixer
from hera_analyzer.importer import Importer, RunOutcome
from hera_analyzer.jobs import SyncJob
from hera_analyzer.models import DocumentSource, RunStatus, Severity
from hera_analyzer.report import ReportWriter

# what can be uploaded: bill PDFs, or ZIP files of them (searched like folders)
UPLOAD_SUFFIXES = (".pdf", ".zip")


@dataclass(frozen=True, slots=True)
class Upload:
    """A file sent through the import form.

    Attributes:
        name: Its name on the user's computer.
        content: Its bytes, as a file object.
    """

    name: str
    content: BinaryIO


@dataclass(slots=True)
class ActionResult:
    """What an action did, for people.

    Attributes:
        title: One line, e.g. "Imported 2 new PDF(s)".
        ok: False when something went wrong (shown in red).
        lines: The details, one per line.
    """

    title: str
    ok: bool = True
    lines: list[str] = field(default_factory=list)


def run_lines(outcomes: Iterable[RunOutcome]) -> list[str]:
    """Describe the parser runs that found something or went wrong, one line each.

    Parsers that found nothing in a document another parser did read are left out (an
    electricity-only PDF has no gas bill), as `hera import` does.

    Args:
        outcomes: The parser runs.

    Returns:
        E.g. "bill.pdf (electricity): ok, 1 period(s)".
    """
    outcomes = list(outcomes)
    found = {o.document_id for o in outcomes if o.status != RunStatus.NOT_APPLICABLE}
    lines = []
    for o in outcomes:
        if o.status == RunStatus.NOT_APPLICABLE and o.document_id in found:
            continue
        detail = f" - {o.message}" if o.message else ""
        lines.append(f"{o.document} ({o.parser}): {o.status}, {o.periods} period(s){detail}")
    return lines


def findings_line(findings: list[Finding]) -> str:
    """Sum up check findings in one line, e.g. "checks: 1 error(s), 2 warning(s), 0 info"."""
    counts = {s: sum(f.severity == s for f in findings) for s in Severity}
    return (
        f"checks: {counts[Severity.ERROR]} error(s), {counts[Severity.WARNING]} warning(s), "
        f"{counts[Severity.INFO]} info"
    )


class ArchiveActions:
    """The `hera` commands of the web UI: import, reparse, check and fix, label, and the exports."""

    def __init__(self, data: DataDir, job: SyncJob) -> None:
        """Work on this data folder, taking turns with this sync job.

        Args:
            data: The data folder.
            job: The server's sync job, whose lock the writing actions hold.
        """
        self.data = data
        self.job = job

    @property
    def report_dir(self) -> Path:
        """Return the folder the reports are written into, as the sync job does."""
        return self.data.root / "report"

    @contextmanager
    def _writing(self, work: str) -> Iterator[sqlite3.Connection]:
        """Hold the archive for this work and open the database.

        Raises:
            SyncBusyError: If a sync or another action is running.
        """
        with self.job.exclusive(work):
            database = Database.open(self.data.db_path)
            try:
                yield database.conn
            finally:
                database.conn.close()

    def _refresh(self, conn: sqlite3.Connection, result: ActionResult) -> None:
        """Rebuild the derived data, run the checks and write the reports, as a sync does."""
        DailyUsage(conn).rebuild()
        result.lines.append(findings_line(Checker(conn).run()))
        ReportWriter(conn).write(self.report_dir)

    def import_uploads(self, uploads: list[Upload]) -> ActionResult:
        """Import uploaded PDFs and ZIP files, like `hera import`.

        Files of another type are skipped. Already imported PDFs are recognised by their
        content and skipped.

        Args:
            uploads: The files sent.

        Returns:
            What was imported.

        Raises:
            SyncBusyError: If a sync or another action is running.
        """
        skipped = [u.name for u in uploads if not u.name.lower().endswith(UPLOAD_SUFFIXES)]
        wanted = [u for u in uploads if u.name.lower().endswith(UPLOAD_SUFFIXES)]
        if not wanted:
            result = ActionResult("Nothing to import: choose PDF or ZIP files.", ok=False)
            result.lines.extend(f"skipped {name}: not a PDF or ZIP file" for name in skipped)
            return result
        with self._writing("import") as conn, tempfile.TemporaryDirectory(prefix="hera-upload-") as scratch:
            for number, upload in enumerate(wanted):
                # only the name's last part is kept, so a crafted name cannot leave the folder
                name = Path(upload.name.replace("\\", "/")).name or f"upload-{number}.pdf"
                target = Path(scratch) / f"{number:03d}" / name
                target.parent.mkdir()
                with target.open("wb") as out:
                    shutil.copyfileobj(upload.content, out)
            report = Importer(conn, self.data).import_paths([Path(scratch)], source=DocumentSource.FOLDER)
            result = ActionResult(
                f"Imported {len(report.imported)} new PDF(s), skipped {len(report.duplicates)} already imported."
            )
            result.lines.extend(run_lines(report.runs))
            result.lines.extend(f"skipped {name}: not a PDF or ZIP file" for name in skipped)
            self._refresh(conn, result)
            result.ok = not any(o.status == RunStatus.FAILED for o in report.runs)
        return result

    def reparse(self, everything: bool) -> ActionResult:
        """Parse archived PDFs again with the current parsers, like `hera reparse`.

        Args:
            everything: Every document, not only those read by an older parser.

        Returns:
            What was parsed.

        Raises:
            SyncBusyError: If a sync or another action is running.
        """
        with self._writing("reparse") as conn:
            outcomes = Importer(conn, self.data).reparse(everything=everything)
            documents = len({o.document_id for o in outcomes})
            result = ActionResult(f"Parsed {documents} document(s) again.")
            result.lines.extend(run_lines(outcomes))
            self._refresh(conn, result)
            result.ok = not any(o.status == RunStatus.FAILED for o in outcomes)
        return result

    def check(self) -> ActionResult:
        """Run the consistency checks, like `hera check`.

        Raises:
            SyncBusyError: If a sync or another action is running.
        """
        with self._writing("check") as conn:
            DailyUsage(conn).rebuild()
            findings = Checker(conn).run()
        errors = sum(f.severity == Severity.ERROR for f in findings)
        return ActionResult("Checks run.", ok=errors == 0, lines=[findings_line(findings)])

    def fix(self) -> ActionResult:
        """Repair the findings that need no decision and check again, like `hera check --fix`.

        Raises:
            SyncBusyError: If a sync or another action is running.
        """
        with self._writing("fix") as conn:
            report = Fixer(conn, self.data).run()
            result = ActionResult(
                f"{len(report.fixed)} fix(es) made." if report.fixed else "Nothing that can be fixed automatically."
            )
            result.lines.extend(report.fixed)
            result.lines.extend(f"left for you: {line}" for line in report.left)
            self._refresh(conn, result)
        return result

    def label(self, supply_id: int, label: str) -> ActionResult:
        """Give a supply a name shown instead of its code, like `hera supplies label`.

        Args:
            supply_id: The supply.
            label: The new label; empty to remove it.

        Returns:
            What changed.

        Raises:
            SyncBusyError: If a sync or another action is running.
        """
        label = label.strip()
        with self._writing("label") as conn:
            with conn:
                changed = conn.execute(
                    "UPDATE supplies SET label = ? WHERE id = ?", (label or None, supply_id)
                ).rowcount
            if changed:
                # the report's tabs show the label
                DailyUsage(conn).rebuild()
                ReportWriter(conn).write(self.report_dir)
        if not changed:
            return ActionResult("No such supply.", ok=False)
        return ActionResult(f"Label set to {label!r}." if label else "Label removed.")

    def csv(self, what: str) -> str:
        """Return one of the views in EXPORTS as CSV, like `hera export csv`.

        Args:
            what: The view's name, a key of EXPORTS.

        Raises:
            KeyError: If it is not one of them.
        """
        if what not in EXPORTS:
            raise KeyError(what)
        database = Database.open(self.data.db_path)
        try:
            out = io.StringIO()
            CsvExporter(database.conn).write(what, out)
            return out.getvalue()
        finally:
            database.conn.close()

    def pdf_zip(self, out: Path, source: str = "all") -> int:
        """Write the archived PDFs into a ZIP file, with the names `hera export pdfs` gives them.

        PDFs missing from the archive are listed in a MISSING.csv inside the ZIP.

        Args:
            out: The ZIP file to write.
            source: all, or only the documents from this source (portal, folder).

        Returns:
            The number of PDFs written.
        """
        database = Database.open(self.data.db_path)
        try:
            pdfs = PdfExporter(database.conn, self.data.root).names(source)
        finally:
            database.conn.close()
        missing = []
        written = 0
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as archive:  # PDFs are compressed already
            for pdf in pdfs:
                path = self.data.root / pdf.archive_path
                if path.is_file():
                    archive.write(path, pdf.name)
                    written += 1
                else:
                    missing.append(pdf.archive_path)
            if missing:
                text = io.StringIO()
                csv.writer(text).writerows([["missing from the archive"], *([m] for m in missing)])
                archive.writestr("MISSING.csv", text.getvalue())
        return written
