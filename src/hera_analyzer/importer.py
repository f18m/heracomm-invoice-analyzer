"""Import PDFs into the archive and the database, and (re)parse archived documents."""
from __future__ import annotations

import hashlib
import shutil
import sqlite3
import tempfile
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from hera_analyzer.config import DataDir
from hera_analyzer.parsing import ParseResult, Parser, all_parsers, extract_pages


@dataclass
class ImportReport:
    imported: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    runs: list["RunOutcome"] = field(default_factory=list)


@dataclass
class RunOutcome:
    document_id: int
    document: str
    parser: str
    status: str
    periods: int
    message: str | None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def find_pdfs(paths: list[Path], scratch: Path) -> Iterator[Path]:
    """PDF files named directly, found under folders (recursively) or inside ZIP files.
    ZIP contents are extracted into scratch."""
    for path in paths:
        if path.is_dir():
            yield from sorted(p for p in path.rglob("*") if p.is_file() and p.suffix.lower() == ".pdf")
        elif path.is_file() and path.suffix.lower() == ".pdf":
            yield path
        elif path.is_file() and zipfile.is_zipfile(path):
            target = Path(tempfile.mkdtemp(dir=scratch))
            with zipfile.ZipFile(path) as archive:
                members = [m for m in archive.infolist() if not m.is_dir() and m.filename.lower().endswith(".pdf")]
                for index, member in enumerate(members):
                    # never trust paths inside an archive: keep the bare name, one folder each to stay unique
                    out = target / f"{index:04d}" / Path(member.filename).name
                    out.parent.mkdir()
                    with archive.open(member) as src, out.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
                    yield out
        else:
            raise FileNotFoundError(f"not a PDF, ZIP or folder: {path}")


def import_paths(conn: sqlite3.Connection, data: DataDir, paths: list[Path], source: str = "folder") -> ImportReport:
    """Copy new PDFs into the archive, record them and parse them. Already imported files
    (same content) are skipped."""
    report = ImportReport()
    with tempfile.TemporaryDirectory() as scratch:
        for pdf in find_pdfs(paths, Path(scratch)):
            _, runs = import_file(conn, data, pdf, source)
            if runs is None:
                report.duplicates.append(pdf.name)
            else:
                report.imported.append(pdf.name)
                report.runs.extend(runs)
    return report


def import_file(conn: sqlite3.Connection, data: DataDir, pdf: Path, source: str = "folder",
                name: str | None = None) -> tuple[int, list[RunOutcome] | None]:
    """Archive, record and parse one PDF (recorded under `name`, default its file name).
    Returns its document id and the parser runs, or None for the runs when the same
    content was already imported (the id is then the existing document's)."""
    digest = sha256_of(pdf)
    row = conn.execute("SELECT id FROM documents WHERE sha256 = ?", (digest,)).fetchone()
    if row:
        return row["id"], None
    archived = data.archive_path_for(digest)
    archived.parent.mkdir(parents=True, exist_ok=True)
    if not archived.exists():
        shutil.copy2(pdf, archived)
    with conn:
        cur = conn.execute(
            "INSERT INTO documents (sha256, archive_path, original_name, size_bytes, source, imported_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (digest, str(archived.relative_to(data.root)), name or pdf.name, archived.stat().st_size, source, _now()),
        )
    return cur.lastrowid, parse_document(conn, data, cur.lastrowid)


def parse_document(conn: sqlite3.Connection, data: DataDir, document_id: int,
                   parsers: list[Parser] | None = None) -> list[RunOutcome]:
    """Run the parsers on an archived document and store one extraction run per parser."""
    doc = conn.execute("SELECT original_name, archive_path FROM documents WHERE id = ?", (document_id,)).fetchone()
    outcomes = []
    try:
        pages = extract_pages(data.root / doc["archive_path"])
        error = None
    except Exception as exc:  # unreadable or corrupt PDF
        pages, error = [], f"cannot read PDF: {exc}"
    for parser in parsers or all_parsers():
        if error:
            result, failure = ParseResult(), error
        else:
            try:
                result, failure = parser.parse_pages(pages), None
            except Exception as exc:
                result, failure = ParseResult(), f"{type(exc).__name__}: {exc}"
        outcomes.append(_store_run(conn, document_id, doc["original_name"], parser, result, failure))
    return outcomes


def supply_id(conn: sqlite3.Connection, utility: str, code: str | None) -> int:
    """The supply with this code (None: the utility's unidentified supply), created if new."""
    row = conn.execute("SELECT id FROM supplies WHERE utility = ? AND code IS ?", (utility, code)).fetchone()
    if row:
        return row["id"]
    return conn.execute("INSERT INTO supplies (utility, code) VALUES (?, ?)", (utility, code)).lastrowid


def _store_run(conn, document_id, name, parser, result: ParseResult, failure: str | None) -> RunOutcome:
    if failure:
        status, message = "failed", failure
    elif not result.periods:
        status = "not_applicable"
        message = "; ".join(result.problems) or f"no {parser.name} period found"
    else:
        missing = [f"period {i}: {', '.join(p.missing)}" for i, p in enumerate(result.periods, 1) if p.missing]
        status = "partial" if missing or result.problems else "ok"
        message = "; ".join([*(f"missing {m}" for m in missing), *result.problems]) or None

    with conn:
        run_id = conn.execute(
            "INSERT INTO extraction_runs (document_id, parser, parser_version, ran_at, status, message)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (document_id, parser.name, parser.version, _now(), status, message),
        ).lastrowid
        for seq, p in enumerate(result.periods, start=1):
            period_id = conn.execute(
                "INSERT INTO billing_periods (run_id, document_id, seq, utility, supply_id, kind, layout,"
                " period_start, period_end, issue_date, quantity, unit, total_eur)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, document_id, seq, p.utility, supply_id(conn, p.utility, p.supply_code), p.kind, p.layout,
                 p.period_start.isoformat(), p.period_end.isoformat(),
                 p.issue_date.isoformat() if p.issue_date else None, p.quantity, p.unit, p.total_eur),
            ).lastrowid
            conn.executemany(
                "INSERT INTO period_values (period_id, name, value, unit) VALUES (?, ?, ?, ?)",
                [(period_id, n, v.value, v.unit) for n, v in p.values.items()],
            )
    return RunOutcome(document_id, name, parser.name, status, len(result.periods), message)


def reparse(conn: sqlite3.Connection, data: DataDir, everything: bool = False) -> list[RunOutcome]:
    """Parse again the documents whose latest run used an older parser version
    (or all documents). Earlier runs are kept."""
    outcomes = []
    for parser in all_parsers():
        rows = conn.execute(
            "SELECT d.id FROM documents d"
            " LEFT JOIN (SELECT document_id, MAX(parser_version) AS v FROM extraction_runs WHERE parser = ?"
            "            GROUP BY document_id) r ON r.document_id = d.id"
            " WHERE ? OR r.v IS NULL OR r.v < ? ORDER BY d.id",
            (parser.name, everything, parser.version),
        ).fetchall()
        for row in rows:
            outcomes.extend(parse_document(conn, data, row["id"], [parser]))
    return outcomes
