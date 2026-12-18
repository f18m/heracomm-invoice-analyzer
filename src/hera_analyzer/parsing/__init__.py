"""Bill parsers: read a PDF's text and return the billed periods found in it."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import pymupdf

from hera_analyzer.models import PeriodKind, Utility


@dataclass(frozen=True, slots=True)
class ParsedValue:
    """One value read from a bill.

    Attributes:
        value: The amount; None when the parser looked for it and did not find it.
        unit: kWh, Smc, mc or EUR.
    """

    value: float | None
    unit: str


@dataclass(frozen=True, slots=True)
class ParsedPeriod:
    """One billed period of one supply, as read from a bill.

    Attributes:
        utility: The utility billed.
        layout: The bill layout the parser recognised.
        period_start: First day billed.
        period_end: Last day billed.
        quantity: Consumption billed, in `unit`; None for an adjustment.
        unit: Unit of the consumption.
        total_eur: The period's total; None if not found.
        issue_date: The bill's issue date, if found.
        supply_code: National code of the supply: POD (electricity), PDR (gas) or the
            contract code (water).
        kind: Usage (consumption billed) or adjustment (a cost with no consumption).
        values: Other values read, by name.
    """

    utility: Utility
    layout: str
    period_start: date
    period_end: date
    quantity: float | None
    unit: str
    total_eur: float | None
    issue_date: date | None = None
    supply_code: str | None = None
    kind: PeriodKind = PeriodKind.USAGE
    values: dict[str, ParsedValue] = field(default_factory=dict)

    @property
    def missing(self) -> list[str]:
        """Return the names of the values that were looked for and not found."""
        names = [name for name, v in self.values.items() if v.value is None]
        if self.supply_code is None:
            names.insert(0, "supply_code")
        if self.total_eur is None:
            names.insert(0, "total_eur")
        return names


@dataclass(slots=True)
class ParseResult:
    """What one parser found in one document.

    Attributes:
        periods: The billed periods read.
        problems: Pages or sections that looked like a bill of this parser's kind but
            could not be read.
    """

    periods: list[ParsedPeriod] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


class BillParser(ABC):
    """Base of the parsers: reads one utility's bills from a PDF's page texts.

    Attributes:
        name: The parser's name, stored with each extraction run.
        version: Bumped whenever the parser reads documents differently, so that
            `hera reparse` reads them again.
        utility: The utility whose bills it reads.
        unit: The unit of the consumption it reads.
    """

    name: str
    version: int
    utility: Utility
    unit: str

    @abstractmethod
    def parse_pages(self, pages: list[str]) -> ParseResult:
        """Read the bills of this parser's utility from a document.

        Args:
            pages: The text of each page of the PDF.

        Returns:
            The periods found, and the problems met.
        """


def all_parsers() -> list[BillParser]:
    """Return one instance of every parser, in the order they run."""
    from hera_analyzer.parsing.electricity import ElectricityParser
    from hera_analyzer.parsing.gas import GasParser
    from hera_analyzer.parsing.water import WaterParser

    return [ElectricityParser(), GasParser(), WaterParser()]


class PdfTextReader:
    """Reads the text of PDF files; the importer's window on PyMuPDF."""

    def pages(self, pdf_path: Path) -> list[str]:
        """Return the text of each page of a PDF.

        Args:
            pdf_path: The PDF file.

        Returns:
            One string per page.
        """
        with pymupdf.open(pdf_path) as doc:  # type: ignore[no-untyped-call]
            return [page.get_text() for page in doc]
