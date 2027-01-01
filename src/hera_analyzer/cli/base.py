"""What the `hera` commands share: the command interface and the console output."""

from __future__ import annotations

import argparse
import sqlite3
from abc import ABC, abstractmethod
from datetime import date
from typing import Any

from hera_analyzer.analysis import DailyUsage
from hera_analyzer.checks import Checker, Finding
from hera_analyzer.config import DataDir
from hera_analyzer.db import Database
from hera_analyzer.fixes import FixReport
from hera_analyzer.importer import RunOutcome
from hera_analyzer.models import RunStatus, Severity

UTILITIES = ["electricity", "gas", "water"]
STATUS_MARK = {
    RunStatus.OK: "ok     ",
    RunStatus.PARTIAL: "PARTIAL",
    RunStatus.NOT_APPLICABLE: "skipped",
    RunStatus.FAILED: "FAILED ",
}

# argparse's object for `add_subparsers()`; its class is private
Subparsers = Any


class Command(ABC):
    """One `hera` command (or a group of subcommands).

    Attributes:
        name: The command's name on the command line.
        help: One line for `hera --help`; also the description unless `description` is set.
        description: The text of `hera NAME --help`, if longer than `help`.
    """

    name: str
    help: str
    description: str | None = None

    def register(self, subparsers: Subparsers) -> argparse.ArgumentParser:
        """Add the command to a parser's subcommands.

        Args:
            subparsers: What `add_subparsers()` returned.

        Returns:
            The command's own parser.
        """
        parser: argparse.ArgumentParser = subparsers.add_parser(
            self.name, help=self.help, description=self.description or self.help
        )
        parser.set_defaults(handler=self)
        self.add_arguments(parser)
        return parser

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:  # noqa: B027 (optional hook)
        """Add the command's options and arguments (default: none)."""

    @abstractmethod
    def run(self, args: argparse.Namespace, data: DataDir) -> int:
        """Run the command.

        Args:
            args: The parsed command line.
            data: The data folder.

        Returns:
            The exit code.
        """


def add_verbose(parser: argparse.ArgumentParser, what: str = "also show info-level check findings") -> None:
    """Add the -v/--verbose option that shows info-level check findings."""
    parser.add_argument("-v", "--verbose", action="store_true", help=what)


def iso_date(text: str) -> date:
    """Parse a YYYY-MM-DD command-line value.

    Raises:
        argparse.ArgumentTypeError: If it is not such a date.
    """
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {text!r}") from None


def open_db(data: DataDir) -> sqlite3.Connection:
    """Open the data folder's database, bringing its schema up to date."""
    return Database.open(data.db_path).conn


def refresh(conn: sqlite3.Connection) -> list[Finding]:
    """Rebuild the derived data and run the checks, after anything that changes periods."""
    DailyUsage(conn).rebuild()
    return Checker(conn).run()


class Console:
    """Prints parser runs and check findings for people."""

    def runs(self, outcomes: list[RunOutcome]) -> None:
        """Print one line per parser run.

        Parsers that found nothing in a document another parser did read are left out (an
        electricity-only PDF has no gas bill).
        """
        found = {o.document_id for o in outcomes if o.status != RunStatus.NOT_APPLICABLE}
        for o in outcomes:
            if o.status == RunStatus.NOT_APPLICABLE and o.document_id in found:
                continue
            detail = f" - {o.message}" if o.message else ""
            print(f"  {STATUS_MARK[o.status]} {o.document} ({o.parser}): {o.periods} period(s){detail}")

    def fixes(self, report: FixReport) -> None:
        """Print what `hera check --fix` repaired, and what it left for a person."""
        for line in report.fixed:
            print(f"  FIXED   {line}")
        for line in report.left:
            print(f"  LEFT    {line}")
        print(f"Fixes: {len(report.fixed)} done, {len(report.left)} left for you to look at")

    def findings(self, findings: list[Finding], verbose: bool) -> None:
        """Print the findings, most serious first, and their counts.

        Args:
            findings: The findings.
            verbose: Also print the info-level ones.
        """
        shown = [f for f in findings if verbose or f.severity != Severity.INFO]
        for f in sorted(shown, key=lambda f: (f.severity.rank, f.check_name)):
            print(f"  {f.severity.upper():7} [{f.check_name}] {f.message}")
        counts = {s: sum(f.severity == s for f in findings) for s in Severity}
        hidden = "" if verbose or not counts[Severity.INFO] else " (use -v to see info)"
        print(
            f"Checks: {counts[Severity.ERROR]} error(s), {counts[Severity.WARNING]} warning(s), "
            f"{counts[Severity.INFO]} info{hidden}"
        )
