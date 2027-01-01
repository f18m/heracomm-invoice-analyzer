"""Commands on the archive: import, reparse, check, list, supplies, dump-text."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from hera_analyzer.cli.base import UTILITIES, Command, Console, add_verbose, open_db, refresh
from hera_analyzer.config import DataDir
from hera_analyzer.fixes import Fixer
from hera_analyzer.importer import Importer
from hera_analyzer.models import PeriodKind, Severity
from hera_analyzer.parsing import PdfTextReader


class ImportCommand(Command):
    """`hera import`: archive, record and parse PDFs."""

    name = "import"
    help = "Import bill PDFs: files, ZIP files, or folders of them (searched recursively)."

    def __init__(self, console: Console) -> None:
        """Print through this console."""
        self.console = console

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add the paths to import; see Command.add_arguments."""
        parser.add_argument("paths", nargs="+")
        add_verbose(parser)

    def run(self, args: argparse.Namespace, data: DataDir) -> int:
        """Import, then run the checks; see Command.run."""
        conn = open_db(data)
        report = Importer(conn, data).import_paths([Path(p) for p in args.paths])
        self.console.runs(report.runs)
        print(f"Imported {len(report.imported)} new PDF(s), skipped {len(report.duplicates)} already imported.")
        self.console.findings(refresh(conn), args.verbose)
        return 0


class ReparseCommand(Command):
    """`hera reparse`: parse archived PDFs again with the current parsers."""

    name = "reparse"
    help = "Parse archived PDFs again with the current parsers."

    def __init__(self, console: Console) -> None:
        """Print through this console."""
        self.console = console

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add --all; see Command.add_arguments."""
        parser.add_argument("--all", action="store_true", help="every document, not only those read by an older parser")
        add_verbose(parser)

    def run(self, args: argparse.Namespace, data: DataDir) -> int:
        """Parse again, then run the checks; see Command.run."""
        conn = open_db(data)
        outcomes = Importer(conn, data).reparse(everything=args.all)
        self.console.runs(outcomes)
        print(f"Parsed {len(outcomes)} document(s) again.")
        self.console.findings(refresh(conn), args.verbose)
        return 0


class CheckCommand(Command):
    """`hera check`: run the consistency checks, and fix the findings that need no decision."""

    name = "check"
    help = "Run the consistency checks, or fix simple findings. Exit code 1 if any error is found."
    description = (
        "Run the consistency checks. Exit code 1 if any error is found. With --fix, first repair the findings "
        "that need no decision: duplicate_bill (the later copy of a bill imported twice is removed, its PDF moved "
        "to the data folder's removed/) and parser_outdated (the documents are read again, as `hera reparse` does)."
    )

    def __init__(self, console: Console) -> None:
        """Print through this console."""
        self.console = console

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add --fix and -v; see Command.add_arguments."""
        parser.add_argument(
            "--fix", action="store_true", help="first repair what needs no decision: duplicate bills, outdated readings"
        )
        add_verbose(parser, "also show info-level findings")

    def run(self, args: argparse.Namespace, data: DataDir) -> int:
        """Fix if asked, then run the checks; exit code 1 if any error is found."""
        conn = open_db(data)
        if args.fix:
            self.console.fixes(Fixer(conn, data).run())
        findings = refresh(conn)
        self.console.findings(findings, args.verbose)
        return 1 if any(f.severity == Severity.ERROR for f in findings) else 0


class ListCommand(Command):
    """`hera list`: list the billed periods."""

    name = "list"
    help = "List the billed periods."

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add the utility and supply filters; see Command.add_arguments."""
        parser.add_argument("--utility", choices=UTILITIES)
        parser.add_argument("--supply", help="only this supply (POD/PDR code or label)")

    def run(self, args: argparse.Namespace, data: DataDir) -> int:
        """Print one line per period; see Command.run."""
        rows = (
            open_db(data)
            .execute(
                "SELECT p.*, c.period_id IS NOT NULL AS cancelled FROM v_periods p"
                " LEFT JOIN v_cancelled_periods c ON c.period_id = p.period_id"
                " WHERE (? IS NULL OR utility = ?) AND (? IS NULL OR supply_code = ? OR supply_name = ?)"
                " ORDER BY utility, supply_name, period_start",
                (args.utility, args.utility, args.supply, args.supply, args.supply),
            )
            .fetchall()
        )
        if not rows:
            print("No billed periods found. Run `hera import <folder>`.")
            return 0
        width = max(len("supply"), *(len(r["supply_name"]) for r in rows)) + 2
        print(
            f"{'utility':<12}{'supply':<{width}}{'from':<12}{'to':<12}{'days':>5}{'quantity':>14}{'total EUR':>11}"
            "  document"
        )
        for r in rows:
            if r["kind"] == PeriodKind.ADJUSTMENT:
                quantity = "adjustment"
            else:
                quantity = f"{r['quantity']:g} {r['unit']}" if r["quantity"] is not None else "-"
            total = f"{r['total_eur']:.2f}" if r["total_eur"] is not None else "-"
            cancelled = "  (cancelled by Hera, not counted)" if r["cancelled"] else ""
            print(
                f"{r['utility']:<12}{r['supply_name']:<{width}}{r['period_start']:<12}{r['period_end']:<12}"
                f"{r['days']:>5}{quantity:>14}{total:>11}  {r['original_name']}{cancelled}"
            )
        return 0


class SuppliesCommand(Command):
    """`hera supplies`: list the supplies, or label one."""

    name = "supplies"
    help = "List the supplies (meter points), or label one."

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add the list and label actions; see Command.add_arguments."""
        parser.set_defaults(action="list")
        actions = parser.add_subparsers(dest="action")
        actions.add_parser("list", help="list the supplies (default)")
        label = actions.add_parser("label", help="give a supply a name, shown instead of its code")
        label.add_argument("supply", help="POD/PDR code or current label")
        label.add_argument("label", help="new label; empty to remove it")

    def run(self, args: argparse.Namespace, data: DataDir) -> int:
        """Label a supply if asked, then list the supplies; see Command.run."""
        conn = open_db(data)
        if args.action == "label":
            with conn:
                changed = conn.execute(
                    "UPDATE supplies SET label = ? WHERE code = ? OR label = ?",
                    (args.label or None, args.supply, args.supply),
                ).rowcount
            if not changed:
                print(f"error: no supply with code or label {args.supply!r}", file=sys.stderr)
                return 2
        # supplies left without periods (e.g. "unidentified" ones after a reparse) are not shown
        rows = conn.execute("SELECT * FROM v_supplies WHERE periods > 0 ORDER BY utility, name").fetchall()
        if not rows:
            print("No supplies yet. Run `hera import <folder>`.")
            return 0
        print(f"{'utility':<12}{'code':<18}{'label':<24}{'from':<12}{'to':<12}{'periods':>7}")
        for r in rows:
            print(
                f"{r['utility']:<12}{r['code'] or '(unidentified)':<18}{r['label'] or '-':<24}"
                f"{r['first_day'] or '-':<12}{r['last_day'] or '-':<12}{r['periods']:>7}"
            )
        return 0


class DumpTextCommand(Command):
    """`hera dump-text`: print a PDF's text, page by page, as the parsers see it.

    Useful to write a parser for a new bill layout. The output contains personal data.
    """

    name = "dump-text"
    help = "Print the text the parsers see in a PDF (contains personal data)."

    def __init__(self, reader: PdfTextReader | None = None) -> None:
        """Read PDFs with this reader (default: PyMuPDF)."""
        self.reader = reader or PdfTextReader()

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add the PDF; see Command.add_arguments."""
        parser.add_argument("pdf")

    def run(self, args: argparse.Namespace, data: DataDir) -> int:
        """Print each page's text; see Command.run."""
        for number, text in enumerate(self.reader.pages(Path(args.pdf)), start=1):
            print(f"===== page {number} =====")
            print(text)
        return 0
