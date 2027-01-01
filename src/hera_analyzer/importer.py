"""Import PDFs into the archive and the database, and (re)parse archived documents."""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import tempfile
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from hera_analyzer.config import DataDir
from hera_analyzer.models import DocumentSource, RunStatus, Utility
from hera_analyzer.parsing import BillParser, ParseResult, PdfTextReader, all_parsers


@dataclass(frozen=True, slots=True)
class RunOutcome:
    """What one parser made of one document.

    Attributes:
        document_id: The document's id.
        document: The document's file name.
        parser: The parser's name.
        status: How the run went.
        periods: How many billed periods it read.
        message: What was missing or went wrong, if anything.
    """

    document_id: int
    document: str
    parser: str
    status: RunStatus
    periods: int
    message: str | None


@dataclass(slots=True)
class ImportReport:
    """What an import did.

    Attributes:
        imported: File names of the new PDFs.
        duplicates: File names of the PDFs already imported (same content).
        runs: The parser runs on the new PDFs.
    """

    imported: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    runs: list[RunOutcome] = field(default_factory=list)


def utc_now() -> str:
    """Return the current time, UTC, to the second, as stored in the database."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def sha256_of(path: Path) -> str:
    """Return the SHA-256 of a file's content, in hex: the identity of an archived PDF."""
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def inserted_id(cursor: sqlite3.Cursor) -> int:
    """Return the id of the row an INSERT just wrote."""
    if cursor.lastrowid is None:
        raise sqlite3.InterfaceError("the statement inserted no row")
    return cursor.lastrowid


class PdfFinder:
    """Finds the PDFs to import among files, folders and ZIP files."""

    def __init__(self, scratch: Path) -> None:
        """Extract ZIP contents under this folder.

        Args:
            scratch: A temporary folder, owned by the caller.
        """
        self.scratch = scratch

    def find(self, paths: list[Path]) -> Iterator[Path]:
        """Yield the PDFs named directly, found under folders (recursively) or inside ZIP files.

        A folder is searched for PDFs and ZIP files alike (e.g. a portal download kept as a
        ZIP next to loose bills), in name order; ZIP files inside a ZIP file are not opened.

        Args:
            paths: Files, folders and ZIP files.

        Yields:
            PDF files; those from ZIP files are extracted into the scratch folder.

        Raises:
            FileNotFoundError: If a path is not a PDF, a ZIP file or a folder.
        """
        for path in paths:
            if path.is_dir():
                for found in sorted(p for p in path.rglob("*") if p.is_file()):
                    suffix = found.suffix.lower()
                    if suffix == ".pdf":
                        yield found
                    elif suffix == ".zip" and zipfile.is_zipfile(found):
                        yield from self._extract(found)
            elif path.is_file() and path.suffix.lower() == ".pdf":
                yield path
            elif path.is_file() and zipfile.is_zipfile(path):
                yield from self._extract(path)
            else:
                raise FileNotFoundError(f"not a PDF, ZIP or folder: {path}")

    def _extract(self, path: Path) -> Iterator[Path]:
        """Yield the PDFs inside a ZIP file, extracted into the scratch folder."""
        target = Path(tempfile.mkdtemp(dir=self.scratch))
        with zipfile.ZipFile(path) as archive:
            members = [m for m in archive.infolist() if not m.is_dir() and m.filename.lower().endswith(".pdf")]
            for index, member in enumerate(members):
                # never trust paths inside an archive: keep the bare name, one folder each to stay unique
                out = target / f"{index:04d}" / Path(member.filename).name
                out.parent.mkdir()
                with archive.open(member) as src, out.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
                yield out


class ExtractionStore:
    """Owns the tables written by parsing: supplies, extraction_runs, billing_periods, period_values."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        """Work on this database.

        Args:
            conn: The database connection.
        """
        self.conn = conn

    def supply_id(self, utility: Utility, code: str | None) -> int:
        """Return the id of the supply with this code, creating it if new.

        Args:
            utility: The supply's utility.
            code: Its code; None for the utility's unidentified supply.

        Returns:
            The supply's id.
        """
        row = self.conn.execute("SELECT id FROM supplies WHERE utility = ? AND code IS ?", (utility, code)).fetchone()
        if row:
            return int(row["id"])
        return inserted_id(self.conn.execute("INSERT INTO supplies (utility, code) VALUES (?, ?)", (utility, code)))

    def store(
        self, document_id: int, name: str, parser: BillParser, result: ParseResult, failure: str | None
    ) -> RunOutcome:
        """Record one parser run on a document, with the periods it read.

        Args:
            document_id: The document's id.
            name: The document's file name.
            parser: The parser that ran.
            result: What it found.
            failure: Why it could not run, if it failed.

        Returns:
            The run's outcome.
        """
        status, message = self._status(parser, result, failure)
        with self.conn:
            run_id = inserted_id(
                self.conn.execute(
                    "INSERT INTO extraction_runs (document_id, parser, parser_version, ran_at, status, message)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (document_id, parser.name, parser.version, utc_now(), status, message),
                )
            )
            for seq, p in enumerate(result.periods, start=1):
                period_id = inserted_id(
                    self.conn.execute(
                        "INSERT INTO billing_periods (run_id, document_id, seq, utility, supply_id, kind, layout,"
                        " period_start, period_end, issue_date, quantity, unit, total_eur)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            run_id,
                            document_id,
                            seq,
                            p.utility,
                            self.supply_id(p.utility, p.supply_code),
                            p.kind,
                            p.layout,
                            p.period_start.isoformat(),
                            p.period_end.isoformat(),
                            p.issue_date.isoformat() if p.issue_date else None,
                            p.quantity,
                            p.unit,
                            p.total_eur,
                        ),
                    )
                )
                self.conn.executemany(
                    "INSERT INTO period_values (period_id, name, value, unit) VALUES (?, ?, ?, ?)",
                    [(period_id, n, v.value, v.unit) for n, v in p.values.items()],
                )
        return RunOutcome(document_id, name, parser.name, status, len(result.periods), message)

    @staticmethod
    def _status(parser: BillParser, result: ParseResult, failure: str | None) -> tuple[RunStatus, str | None]:
        """Return a run's status and message from what the parser found."""
        if failure:
            return RunStatus.FAILED, failure
        if not result.periods:
            return RunStatus.NOT_APPLICABLE, "; ".join(result.problems) or f"no {parser.name} period found"
        missing = [f"period {i}: {', '.join(p.missing)}" for i, p in enumerate(result.periods, 1) if p.missing]
        status = RunStatus.PARTIAL if missing or result.problems else RunStatus.OK
        return status, "; ".join([*(f"missing {m}" for m in missing), *result.problems]) or None


class Importer:
    """Archives PDFs, records them in the documents table and runs the parsers on them."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        data: DataDir,
        parsers: list[BillParser] | None = None,
        reader: PdfTextReader | None = None,
    ) -> None:
        """Work on this database and data folder.

        Args:
            conn: The database connection.
            data: The data folder (holds the archive).
            parsers: The parsers to run (default: all of them).
            reader: Reads the PDFs' text (default: PyMuPDF).
        """
        self.conn = conn
        self.data = data
        self.parsers = all_parsers() if parsers is None else parsers
        self.reader = reader or PdfTextReader()
        self.store = ExtractionStore(conn)

    def import_paths(self, paths: list[Path], source: DocumentSource = DocumentSource.FOLDER) -> ImportReport:
        """Copy new PDFs into the archive, record them and parse them.

        Args:
            paths: Files, folders (searched recursively) and ZIP files.
            source: Where the PDFs come from.

        Returns:
            What was imported, and what was skipped because the same content was imported before.
        """
        report = ImportReport()
        with tempfile.TemporaryDirectory() as scratch:
            for pdf in PdfFinder(Path(scratch)).find(paths):
                _, runs = self.import_file(pdf, source)
                if runs is None:
                    report.duplicates.append(pdf.name)
                else:
                    report.imported.append(pdf.name)
                    report.runs.extend(runs)
        return report

    def import_file(
        self, pdf: Path, source: DocumentSource = DocumentSource.FOLDER, name: str | None = None
    ) -> tuple[int, list[RunOutcome] | None]:
        """Archive, record and parse one PDF.

        Args:
            pdf: The PDF file.
            source: Where it comes from.
            name: The name to record it under (default: its file name).

        Returns:
            Its document id and the parser runs; the runs are None when the same content was
            already imported (the id is then the existing document's), or is a duplicate that
            `hera check --fix` removed (the id is then that of the copy that stayed).
        """
        digest = sha256_of(pdf)
        row = self.conn.execute("SELECT id FROM documents WHERE sha256 = ?", (digest,)).fetchone()
        if row is None:
            # a copy that `hera check --fix` removed: the bill is in the archive under the other copy
            row = self.conn.execute(
                "SELECT kept_document_id AS id FROM removed_documents WHERE sha256 = ?", (digest,)
            ).fetchone()
        if row:
            return int(row["id"]), None
        archived = self.data.archive_path_for(digest)
        archived.parent.mkdir(parents=True, exist_ok=True)
        if not archived.exists():
            shutil.copy2(pdf, archived)
        with self.conn:
            cursor = self.conn.execute(
                "INSERT INTO documents (sha256, archive_path, original_name, size_bytes, source, imported_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    digest,
                    str(archived.relative_to(self.data.root)),
                    name or pdf.name,
                    archived.stat().st_size,
                    source,
                    utc_now(),
                ),
            )
        document_id = inserted_id(cursor)
        return document_id, self.parse_document(document_id)

    def parse_document(self, document_id: int, parsers: list[BillParser] | None = None) -> list[RunOutcome]:
        """Run parsers on an archived document and record one extraction run per parser.

        Args:
            document_id: The document's id.
            parsers: The parsers to run (default: this importer's).

        Returns:
            The runs' outcomes, in parser order.
        """
        doc = self.conn.execute(
            "SELECT original_name, archive_path FROM documents WHERE id = ?", (document_id,)
        ).fetchone()
        error: str | None = None
        try:
            pages = self.reader.pages(self.data.root / doc["archive_path"])
        except Exception as exc:  # an unreadable or corrupt PDF is recorded as a failed run
            pages, error = [], f"cannot read PDF: {exc}"
        outcomes = []
        for parser in parsers or self.parsers:
            failure = error
            result = ParseResult()
            if not failure:
                try:
                    result = parser.parse_pages(pages)
                except Exception as exc:  # a parser bug must not stop the import; it is recorded
                    failure = f"{type(exc).__name__}: {exc}"
            outcomes.append(self.store.store(document_id, doc["original_name"], parser, result, failure))
        return outcomes

    def reparse(self, everything: bool = False) -> list[RunOutcome]:
        """Parse again the documents whose latest run used an older parser version.

        Earlier runs are kept; the views use the latest one.

        Args:
            everything: Parse all documents again, whatever read them.

        Returns:
            The new runs' outcomes.
        """
        outcomes = []
        for parser in self.parsers:
            rows = self.conn.execute(
                "SELECT d.id FROM documents d"
                " LEFT JOIN (SELECT document_id, MAX(parser_version) AS v FROM extraction_runs WHERE parser = ?"
                "            GROUP BY document_id) r ON r.document_id = d.id"
                " WHERE ? OR r.v IS NULL OR r.v < ? ORDER BY d.id",
                (parser.name, everything, parser.version),
            ).fetchall()
            for row in rows:
                outcomes.extend(self.parse_document(row["id"], [parser]))
        return outcomes
