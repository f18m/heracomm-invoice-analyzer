"""Hera electricity bills ("Bolletta energia elettrica").

Two layouts are known: the legacy one ("Periodo: dal ... al ...") and the one used
from 2026 ("Periodo oggetto di fatturazione: dal ... al ..."). A PDF can hold several
billed periods (several electricity sections, or electricity next to gas); each section
starts on a page that carries a billing period.
"""
from __future__ import annotations

import re
from datetime import date, datetime

from hera_analyzer.parsing import ParsedPeriod, ParsedValue, ParseResult

LEGACY = "legacy"
LAYOUT_2026 = "hera_2026"

GAS_HEADER = "Bolletta gas"
ELECTRICITY_MARKERS = (
    "Bolletta energia elettrica",
    "Energia elettrica",
    "Scontrino dell’energia",
    "Scontrino dell'energia",
)

PERIOD_RE = {
    LEGACY: r"Periodo:\s*dal\s*(\d{2}\.\d{2}\.\d{4})\s*al\s*(\d{2}\.\d{2}\.\d{4})",
    LAYOUT_2026: r"Periodo\s+oggetto\s+di\s+fatturazione:\s*dal\s*(\d{2}\.\d{2}\.\d{4})\s*al\s*(\d{2}\.\d{2}\.\d{4})",
}

# Cost lines, named after the bill. "totale" becomes the period's total_eur.
COST_RE = {
    LEGACY: {
        "materia_energia_eur": r"Spesa per la materia energia\s+([-\d.,]+)\s*€",
        "trasporto_e_contatore_eur": r"Spesa per il trasporto e la gestione del contatore\s+([-\d.,]+)\s*€",
        "oneri_di_sistema_eur": r"Spesa per oneri di sistema\s+([-\d.,]+)\s*€",
        "imposte_e_iva_eur": r"Totale imposte e IVA\s+([-\d.,]+)\s*€",
        "totale": r"Totale bolletta/contratto\s+([-\d.,]+)\s*€",
    },
    LAYOUT_2026: {
        "materia_energia_eur": r"Quota per consumi\s+[-\d.,]+\s*kWh\s+([-\d.,]+)\s*€",
        "trasporto_e_contatore_eur": r"Quota fissa e quota potenza\s+[-\d.,]+\s*mesi\s+([-\d.,]+)\s*€",
        "oneri_di_sistema_eur": r"[-\d.,]+\s*kW\s+per\s+[-\d.,]+\s*mesi\s+([-\d.,]+)\s*€",
        "imposte_e_iva_eur": r"Accise e IVA\s+([-\d.,]+)\s*€",
        "totale": r"Totale bolletta\s+([-\d.,]+)\s*€",
    },
}

# Billed consumption: F1, F2+F3 and total kWh, in this order.
CONSUMPTION_RE = {
    LEGACY: [
        r"Consumo fatturato.*?([-\d.,]+)\s+([-\d.,]+)\s+([-\d.,]+)\s*kWh",
        r"Consumo fatturato\s*\(Chilowatt\s+orari\)\s*([-\d.,]+)\s*([-\d.,]+)\s*([-\d.,]+)\s*kWh",
    ],
    LAYOUT_2026: [
        r"Consumo fatturato\s*\(Chilowatt\s*orari\)\s*([-\d.,]+)\s*([-\d.,]+)\s*([-\d.,]+)",
        r"F1\s*\(kWh\)\s*F2\+F3\s*\(kWh\)\s*Totale\s*\(kWh\).*?\(\d+\s+giorni\)\s*([-\d.,]+)\s*([-\d.,]+)\s*([-\d.,]+)",
    ],
}

_FLAGS = re.IGNORECASE | re.DOTALL


def italian_number(text: str) -> float | None:
    """'1.234,56' -> 1234.56; None if it is not a number."""
    try:
        return float(text.replace(".", "").replace(",", "."))
    except ValueError:
        return None


def _layouts_from(preferred: str) -> list[str]:
    """The detected layout first, then the others as fallback."""
    return [preferred] + [layout for layout in PERIOD_RE if layout != preferred]


def _search(patterns: list[str], text: str) -> re.Match | None:
    for pattern in patterns:
        match = re.search(pattern, text, _FLAGS)
        if match:
            return match
    return None


def detect_layout(text: str) -> str:
    if re.search(r"Periodo\s+oggetto\s+di\s+fatturazione", text, re.IGNORECASE):
        return LAYOUT_2026
    return LEGACY


def split_sections(pages: list[str]) -> list[str]:
    """Group the electricity pages into sections, one per billed period.

    Gas pages are skipped. Collection starts at the first page with an electricity marker
    or a billing period; each page with a billing period starts a new section.
    """
    sections: list[str] = []
    current = ""
    collecting = False
    for page in pages:
        if GAS_HEADER in page:
            continue
        has_period = _search(list(PERIOD_RE.values()), page) is not None
        if has_period or any(marker in page for marker in ELECTRICITY_MARKERS):
            collecting = True
        if not collecting:
            continue
        if has_period and current:
            sections.append(current)
            current = ""
        current += page
    if current:
        sections.append(current)
    return sections


class ElectricityParser:
    name = "electricity"
    version = 1

    def parse_pages(self, pages: list[str]) -> ParseResult:
        result = ParseResult()
        for index, section in enumerate(split_sections(pages), start=1):
            period, problem = self.parse_section(section)
            if period:
                result.periods.append(period)
            elif problem:
                result.problems.append(f"section {index}: {problem}")
        return result

    def parse_section(self, text: str) -> tuple[ParsedPeriod | None, str | None]:
        layout = detect_layout(text)
        layouts = _layouts_from(layout)

        period_match = _search([PERIOD_RE[name] for name in layouts], text)
        if not period_match:
            return None, "billing period not found"
        try:
            start = datetime.strptime(period_match.group(1), "%d.%m.%Y").date()
            end = datetime.strptime(period_match.group(2), "%d.%m.%Y").date()
        except ValueError:
            return None, f"invalid billing period dates {period_match.group(1)}-{period_match.group(2)}"
        if end < start:
            return None, f"billing period ends before it starts ({start} - {end})"

        consumption = None
        for name in layouts:
            consumption = _search(CONSUMPTION_RE[name], text)
            if consumption:
                break
        if not consumption:
            # without consumption the period is useless for analysis
            return None, f"consumption not found for period {start} - {end}"
        f1, f23, total_kwh = (italian_number(consumption.group(i)) for i in (1, 2, 3))

        costs = {line: self._cost(text, line, layouts) for line in COST_RE[layout]}
        total_eur = costs.pop("totale")

        values = {
            "f1_kwh": ParsedValue(f1, "kWh"),
            "f23_kwh": ParsedValue(f23, "kWh"),
            **{line: ParsedValue(amount, "EUR") for line, amount in costs.items()},
        }
        return ParsedPeriod(
            utility="electricity",
            layout=layout,
            period_start=start,
            period_end=end,
            quantity=total_kwh,
            unit="kWh",
            total_eur=total_eur,
            values=values,
        ), None

    @staticmethod
    def _cost(text: str, line: str, layouts: list[str]) -> float | None:
        for name in layouts:
            match = re.search(COST_RE[name][line], text, _FLAGS)
            if match:
                return italian_number(match.group(1))
        return None
