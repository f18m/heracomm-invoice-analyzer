"""Commands that write the data out: report and export."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from hera_analyzer.analysis import DailyUsage
from hera_analyzer.cli.base import UTILITIES, Command, open_db
from hera_analyzer.config import DataDir
from hera_analyzer.export import EXPORTS, SOURCES, CsvExporter, PdfExporter
from hera_analyzer.report import ReportWriter


class ReportCommand(Command):
    """`hera report`: write the HTML pages of each supply."""

    name = "report"
    help = "Write the HTML report: one page, a tab per supply, with each year against earlier years."

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add the output folder and the filters; see Command.add_arguments."""
        parser.add_argument("--out", help="output folder (default: <data-dir>/report); the page is index.html")
        parser.add_argument("--utility", choices=UTILITIES, help="only this utility's supplies")
        parser.add_argument("--supply", help="only this supply (POD/PDR code or label)")

    def run(self, args: argparse.Namespace, data: DataDir) -> int:
        """Write the pages; see Command.run."""
        conn = open_db(data)
        DailyUsage(conn).rebuild()
        out_dir = Path(args.out) if args.out else data.root / "report"
        written = ReportWriter(conn).write(out_dir, args.utility, args.supply)
        for path in written:
            print(f"Wrote {path}")
        if not written:
            print("No supply with billed consumption matches; nothing written.")
        return 0


class ExportCommand(Command):
    """`hera export`: a view as CSV, or the archived PDFs with readable names."""

    name = "export"
    help = "Export data to CSV, or copy the archived PDFs with readable names."

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add the format, the view and the options; see Command.add_arguments."""
        parser.add_argument(
            "format",
            choices=["csv", "pdfs"],
            help="csv: one view as a CSV file; pdfs: every archived bill, named like "
            "2025-03-10_electricity-gas.pdf (issue date, utilities, supply labels)",
        )
        parser.add_argument("what", nargs="?", choices=sorted(EXPORTS), help="csv only: the view to export")
        parser.add_argument(
            "--out",
            help="csv: output file (default: <what>.csv), - for standard output; "
            "pdfs: the folder to copy into (needed)",
        )
        parser.add_argument(
            "--source",
            choices=SOURCES,
            default="all",
            help="pdfs only: all bills (default), those downloaded from the portal, or those imported from files",
        )

    def run(self, args: argparse.Namespace, data: DataDir) -> int:
        """Export; see Command.run."""
        if args.format == "pdfs":
            return self._pdfs(args, data)
        if args.what is None:
            print(f"error: say what to export: {', '.join(sorted(EXPORTS))}", file=sys.stderr)
            return 2
        conn = open_db(data)
        DailyUsage(conn).rebuild()
        exporter = CsvExporter(conn)
        if args.out == "-":
            exporter.export(args.what, None)
            return 0
        out = Path(args.out) if args.out else Path(f"{args.what}.csv")
        rows = exporter.export(args.what, out)
        print(f"Wrote {rows} row(s) to {out}")
        return 0

    def _pdfs(self, args: argparse.Namespace, data: DataDir) -> int:
        """Copy the archived PDFs into --out."""
        if args.what is not None:
            print("error: `hera export pdfs` takes no table name; use --source to choose the bills", file=sys.stderr)
            return 2
        if not args.out or args.out == "-":
            print("error: `hera export pdfs` needs --out DIR", file=sys.stderr)
            return 2
        result = PdfExporter(open_db(data), data.root).export(Path(args.out), args.source)
        print(f"Copied {len(result.copied)} PDF(s) to {args.out}; {len(result.unchanged)} already there.")
        for path in result.missing:
            print(f"warning: {path} is missing from the archive", file=sys.stderr)
        return 1 if result.missing else 0
