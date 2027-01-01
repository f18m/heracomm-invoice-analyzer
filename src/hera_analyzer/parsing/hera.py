"""Text helpers shared by the parsers of Hera bills.

A Hera PDF bundles one or more bills ("Bolletta energia elettrica", "Bolletta gas"), each
covering one billed period of one supply. Each bill starts on a page that carries its
billing period; the pages before the first one (cover letter, account summary) belong to
no bill.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime

from hera_analyzer.models import PeriodKind
from hera_analyzer.parsing import BillParser, ParsedPeriod, ParsedValue, ParseResult

FLAGS = re.IGNORECASE | re.DOTALL

GAS_HEADER = "Bolletta gas"
# 2026 layout: one PDF per service, each page of the bill headed by the service and its
# page number ("Gas" / "pag.  2"), the first one also saying "Servizio fatturato: Gas".
GAS_2026_RE = r"^\s*Gas\s*\n\s*pag\.\s*\d+|Servizio\s+fatturato:\s*Gas\b"


def is_gas_page(page: str) -> bool:
    """Tell whether a page belongs to a gas bill.

    Args:
        page: The page's text.

    Returns:
        True for a page headed "Bolletta gas" (legacy) or "Gas / pag. N" (2026).
    """
    return GAS_HEADER in page or re.search(GAS_2026_RE, page) is not None


LEGACY = "legacy"
LAYOUT_2026 = "hera_2026"

PERIOD_RE = {
    LEGACY: r"Periodo:\s*dal\s*(\d{2}\.\d{2}\.\d{4})\s*al\s*(\d{2}\.\d{2}\.\d{4})",
    LAYOUT_2026: r"Periodo\s+oggetto\s+di\s+fatturazione:\s*dal\s*(\d{2}\.\d{2}\.\d{4})\s*al\s*(\d{2}\.\d{2}\.\d{4})",
}

TRASPORTO_E_ONERI_RE = r"Spesa per il trasporto, la gestione del contatore ed oneri di sistema\s+([-\d.,]+)\s*€"

# Legacy bills that replace an estimate print the cost of the energy or gas itself before the
# estimate is taken off, then what was already charged for it: "Acconti spesa per la materia
# energia  -16,56 €". The billed consumption is net, so only their sum goes with it.
ACCONTI_MATERIA_RE = r"Acconti spesa per la materia (?:energia|gas naturale)\s+([-\d.,]+)\s*€"
# 2026 layout: the supplier's part of "Quota per consumi", with its price per unit. "Quota fissa"
# has a sub-line of the same name, priced per month, which is not a price of the energy.
VENDITA_RE = (
    r"Quota per consumi\s+[-\d.,]+\s*(?:kWh|Smc)\s+[-\d.,]+\s*€\s+[-\d.,]+\s*€/(?:kWh|Smc)\s+"
    r"di cui spesa per la vendita[^\n]*\n\s*([-\d.,]+)\s*€"
)

# "Data emissione 25.06.2018" (until 2019 and from 2026), otherwise the footer
# "Segue fattura elettronica Hera Comm n. 4123... del 10.03.2023" (or "Segue bolletta ...").
ISSUE_DATE_RE = [
    r"Data\s+emissione:?\s*(\d{2}\.\d{2}\.\d{4})",
    r"(?:fattura\s+elettronica|bolletta)\s+Hera\s+Comm\s+n\.\s*\d+\s+del\s+(\d{2}\.\d{2}\.\d{4})",
]


def italian_number(text: str) -> float | None:
    """Convert an Italian-formatted number to a float.

    Args:
        text: The number as printed on a bill, e.g. "1.234,56".

    Returns:
        The value (1234.56), or None if the text is not a number.
    """
    try:
        return float(text.replace(".", "").replace(",", "."))
    except ValueError:
        return None


def italian_date(text: str) -> date | None:
    """Convert a date printed on a bill.

    Args:
        text: The date, e.g. "31.12.2025".

    Returns:
        The date, or None if the text is not a valid date.
    """
    try:
        return datetime.strptime(text, "%d.%m.%Y").date()
    except ValueError:
        return None


def search(patterns: list[str], text: str) -> re.Match[str] | None:
    """Search the text with each pattern in turn.

    Args:
        patterns: Regular expressions, tried in order (case-insensitive, dot matches newline).
        text: The text to search.

    Returns:
        The match of the first pattern that matches, or None.
    """
    for pattern in patterns:
        match = re.search(pattern, text, FLAGS)
        if match:
            return match
    return None


def has_period(text: str) -> bool:
    """Tell whether the text carries a billing period, in any known layout."""
    return search(list(PERIOD_RE.values()), text) is not None


def detect_layout(text: str) -> str:
    """Return the layout of a bill section: LAYOUT_2026 or LEGACY."""
    if re.search(r"Periodo\s+oggetto\s+di\s+fatturazione", text, re.IGNORECASE):
        return LAYOUT_2026
    return LEGACY


def layouts_from(preferred: str) -> list[str]:
    """Return the layouts to try: the detected one first, then the others as fallback."""
    return [preferred] + [layout for layout in PERIOD_RE if layout != preferred]


def billing_period(text: str, layouts: list[str]) -> tuple[tuple[date, date] | None, str | None]:
    """Read a section's billing period.

    Args:
        text: The section's text.
        layouts: The layouts whose period line to look for, in order.

    Returns:
        The first and last day billed, or None and a description of the problem.
    """
    match = search([PERIOD_RE[name] for name in layouts], text)
    if not match:
        return None, "billing period not found"
    start, end = italian_date(match.group(1)), italian_date(match.group(2))
    if not start or not end:
        return None, f"invalid billing period dates {match.group(1)}-{match.group(2)}"
    if end < start:
        return None, f"billing period ends before it starts ({start} - {end})"
    return (start, end), None


def issue_date(text: str) -> date | None:
    """Return the bill's issue date ("Data emissione", or the e-invoice footer's), if printed."""
    match = search(ISSUE_DATE_RE, text)
    return italian_date(match.group(1)) if match else None


def split_sections(pages: list[str], is_own_page: Callable[[str], bool]) -> list[str]:
    """Group a parser's pages into sections, one per billed period.

    Each own page that carries a billing period starts a new section; pages before the first
    one (cover letter, account summary) are not part of any.

    Args:
        pages: The text of each page.
        is_own_page: Tells the pages of the parser's utility.

    Returns:
        The text of each section.
    """
    sections: list[str] = []
    current: str | None = None
    for page in pages:
        if not is_own_page(page):
            continue
        if has_period(page):
            if current is not None:
                sections.append(current)
            current = ""
        if current is not None:
            current += page
    if current is not None:
        sections.append(current)
    return sections


def zero_if_left_out(costs: dict[str, float | None], total_eur: float | None) -> dict[str, float | None]:
    """Set to zero the one cost line a bill left out because it was zero.

    Bills leave out a cost line that is zero (e.g. system charges, zeroed by law at the end
    of 2022). If exactly one line is missing and the printed ones add up to the total to the
    cent, the missing one is zero; otherwise it stays missing.

    Args:
        costs: Cost lines by name; None for a line not found.
        total_eur: The bill's total.

    Returns:
        The cost lines, with the missing one set to 0.0 when the total proves it.
    """
    missing = [line for line, amount in costs.items() if amount is None]
    if total_eur is None or len(missing) != 1:
        return costs
    if abs(sum(amount for amount in costs.values() if amount is not None) - total_eur) < 0.005:
        return {**costs, missing[0]: 0.0}
    return costs


class HeraBillParser(BillParser):
    """Base of the parsers for one utility's bills. Subclasses give the patterns.

    A section with a billing period and a total but neither consumption nor the "materia"
    cost line is an adjustment (e.g. "Altre partite" charged by a regulator's decision):
    it is kept as a cost-only period. A section with "materia" but no consumption is a
    bill the parser failed to read, and is reported as a problem.
    """

    # cost lines per layout, named after the bill; "totale" becomes the period's total_eur
    cost_re: dict[str, dict[str, str]]
    # consumption per layout; see consumption_values for the groups
    consumption_re: dict[str, list[str]]
    # the supply's national code (POD for electricity, PDR for gas) in group 1
    supply_re: list[str]
    # cost line for the energy or gas itself, without transport, system charges and taxes
    materia_line: str

    def is_own_page(self, page: str) -> bool:
        """Tell whether a page belongs to this parser's utility."""
        raise NotImplementedError

    def is_own_section(self, text: str) -> bool:
        """Tell whether a section is a bill of this parser's utility (default: all are)."""
        return True

    def consumption_values(self, match: re.Match[str]) -> tuple[float | None, dict[str, ParsedValue]]:
        """Read the consumption from a match of one of `consumption_re`.

        Args:
            match: The match; group 1 is the total consumption.

        Returns:
            The total consumption, and any other values by name.
        """
        return italian_number(match.group(1)), {}

    def parse_pages(self, pages: list[str]) -> ParseResult:
        """Read every section of the parser's utility; see BillParser.parse_pages."""
        result = ParseResult()
        document_issue_date = issue_date("".join(pages))
        sections = [s for s in split_sections(pages, self.is_own_page) if self.is_own_section(s)]
        for index, section in enumerate(sections, start=1):
            period, problem = self.parse_section(section)
            if period:
                result.periods.append(replace(period, issue_date=period.issue_date or document_issue_date))
            elif problem:
                result.problems.append(f"section {index}: {problem}")
        return result

    def parse_section(self, text: str) -> tuple[ParsedPeriod | None, str | None]:
        """Read one billed period.

        Args:
            text: The section's text.

        Returns:
            The period, or None and a description of the problem (None as well when the
            section is not worth reporting).
        """
        layout = detect_layout(text)
        layouts = layouts_from(layout)
        dates, problem = billing_period(text, layouts)
        if not dates:
            return None, problem
        start, end = dates

        costs = {line: self._cost(text, line, layouts) for line in self.cost_re[layout]}
        total_eur = costs.pop("totale")
        supply = search(self.supply_re, text)

        consumption = None
        for name in layouts:
            consumption = search(self.consumption_re.get(name, []), text)
            if consumption:
                break
        if not consumption:
            if costs.get(self.materia_line) is None and total_eur is not None:
                return self._period(text, layout, start, end, total_eur, supply, None, PeriodKind.ADJUSTMENT), None
            # without consumption the period is useless for analysis
            return None, f"consumption not found for period {start} - {end}"

        quantity, extra = self.consumption_values(consumption)
        costs = self.combine_costs(costs, text)
        if quantity == 0 and costs.get(self.materia_line) is None:
            # nothing consumed: the bill prints no consumption quota (seen on 2026 gas bills)
            costs[self.materia_line] = 0.0
        costs = zero_if_left_out(costs, total_eur) | self.purchase_costs(text, layout, quantity)
        values = {**extra, **{line: ParsedValue(amount, "EUR") for line, amount in costs.items()}}
        return self._period(text, layout, start, end, total_eur, supply, quantity, PeriodKind.USAGE, values), None

    def _period(
        self,
        text: str,
        layout: str,
        start: date,
        end: date,
        total_eur: float | None,
        supply: re.Match[str] | None,
        quantity: float | None,
        kind: PeriodKind,
        values: dict[str, ParsedValue] | None = None,
    ) -> ParsedPeriod:
        """Build a period of this parser's utility from what parse_section read."""
        return ParsedPeriod(
            utility=self.utility,
            layout=layout,
            period_start=start,
            period_end=end,
            quantity=quantity,
            unit=self.unit,
            total_eur=total_eur,
            issue_date=issue_date(text),
            supply_code=supply.group(1) if supply else None,
            kind=kind,
            values=values or {},
        )

    def combine_costs(self, costs: dict[str, float | None], text: str) -> dict[str, float | None]:
        """Keep a combined transport-and-system-charges line as one cost.

        Bills until 2022 print transport and system charges as one line: keep it as
        trasporto_e_oneri_eur instead of reporting the two separate lines as missing.

        Args:
            costs: Cost lines by name; None for a line not found.
            text: The section's text.

        Returns:
            The cost lines.
        """
        match = re.search(TRASPORTO_E_ONERI_RE, text, FLAGS)
        if not match:
            return costs
        separate = ("trasporto_e_contatore_eur", "oneri_di_sistema_eur")
        costs = {line: amount for line, amount in costs.items() if line not in separate or amount is not None}
        costs["trasporto_e_oneri_eur"] = italian_number(match.group(1))
        return costs

    @staticmethod
    def purchase_costs(text: str, layout: str, quantity: float | None) -> dict[str, float | None]:
        """Read what the cost lines leave out of the price of the energy or gas itself.

        These lines are not further costs: they correct or detail the "materia" line (see
        v_purchase_prices, which works out the price from them).

        Args:
            text: The section's text.
            layout: The section's layout.
            quantity: The billed consumption.

        Returns:
            acconti_materia_eur on a legacy bill that takes off an estimate; vendita_eur on a
            2026 bill, None if it bills consumption but the line was not found.
        """
        if layout == LAYOUT_2026:
            match = re.search(VENDITA_RE, text, FLAGS)
            if match:
                return {"vendita_eur": italian_number(match.group(1))}
            # nothing consumed: the bill has no consumption quota, so nothing was bought
            return {"vendita_eur": 0.0 if quantity == 0 else None}
        match = re.search(ACCONTI_MATERIA_RE, text, FLAGS)
        return {"acconti_materia_eur": italian_number(match.group(1))} if match else {}

    def _cost(self, text: str, line: str, layouts: list[str]) -> float | None:
        """Return the amount of one cost line, trying each layout's pattern in turn."""
        for name in layouts:
            pattern = self.cost_re.get(name, {}).get(line)
            match = re.search(pattern, text, FLAGS) if pattern else None
            if match:
                return italian_number(match.group(1))
        return None
