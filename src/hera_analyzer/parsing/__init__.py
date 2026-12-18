"""Bill parsers: read a PDF's text and return the billed periods found in it."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Protocol

import pymupdf


@dataclass
class ParsedValue:
    value: float | None  # None: the parser looked for it and did not find it
    unit: str            # kWh, Smc, m3, EUR


@dataclass
class ParsedPeriod:
    utility: str         # electricity, gas, water
    layout: str          # bill layout the parser recognised
    period_start: date
    period_end: date
    quantity: float | None
    unit: str
    total_eur: float | None
    issue_date: date | None = None
    # national code of the supply: POD (electricity) or PDR (gas)
    supply_code: str | None = None
    # usage: consumption billed for the period; adjustment: a cost with no consumption
    kind: str = "usage"
    values: dict[str, ParsedValue] = field(default_factory=dict)

    @property
    def missing(self) -> list[str]:
        """Names of values that were looked for and not found."""
        names = [name for name, v in self.values.items() if v.value is None]
        if self.supply_code is None:
            names.insert(0, "supply_code")
        if self.total_eur is None:
            names.insert(0, "total_eur")
        return names


@dataclass
class ParseResult:
    periods: list[ParsedPeriod] = field(default_factory=list)
    # pages or sections that looked like a bill of this parser's kind but could not be read
    problems: list[str] = field(default_factory=list)


class Parser(Protocol):
    name: str
    version: int

    def parse_pages(self, pages: list[str]) -> ParseResult: ...


def extract_pages(pdf_path: Path) -> list[str]:
    """Text of each page of a PDF."""
    with pymupdf.open(pdf_path) as doc:
        return [page.get_text() for page in doc]


def all_parsers() -> list[Parser]:
    from hera_analyzer.parsing.electricity import ElectricityParser
    from hera_analyzer.parsing.gas import GasParser
    from hera_analyzer.parsing.water import WaterParser

    return [ElectricityParser(), GasParser(), WaterParser()]
