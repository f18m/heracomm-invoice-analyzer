"""Hera water bills ("Servizio idrico integrato").

A water bill sits in its own PDF, possibly followed by the waste (TARI) bill of the same
address, which has its own contract code and total. The water part is the block from its
"Codice contratto" through its summary lines ("Riepilogo quota acquedotto", ...), "Totale
contratto" and the consumption lines, ending at "Consumo fatturato (metri cubi)":

    Codice contratto: 1234567890
    Riepilogo quota fissa              3,58 €
    Riepilogo quota acquedotto        17,28 €
    ...
    Acconti precedenti riportati in detrazione   -6,59 €
    IVA 10%  su imponibile 42,72 €     4,27 €
    Totale contratto                  46,99 €
    Consumo rilevato dal 11.08.2025 al 29.09.2025 (50 giorni)   16,000 mc
    Consumi detratti già fatturati in acconto                    -3,000 mc
    Consumo stimato dal 30.09.2025 al 20.10.2025 (21 giorni)     6,000 mc
    Consumo fatturato (metri cubi)    19,000 mc

Like electricity and gas, each bill nets out the previous bill's estimate: the billed
quantity and total are net, and the period runs from the first consumption line to the
last. Water has no national supply code: the contract code stands for the supply (it is
also the portal's contract id, which lets `hera portal sync` match water bills).
"""
from __future__ import annotations

import re

from hera_analyzer.parsing import ParsedPeriod, ParsedValue, ParseResult
from hera_analyzer.parsing.hera import FLAGS, LAYOUT_2026, italian_date, italian_number, issue_date

ANCHOR = "Riepilogo quota acquedotto"
CONTRACT_RE = r"Codice contratto:?\s*(\d{6,})"
SUMMARY_RE = r"Riepilogo\s+([^\n€]+?)\s*\n?\s*([-\d.,]+)\s*€"
DEDUCTED_EUR_RE = r"Acconti precedenti riportati in detrazione\s*\n?\s*([-\d.,]+)\s*€"
VAT_RE = r"IVA\s+\d+\s*%\s+su imponibile\s+[-\d.,]+\s*€\s*\n?\s*([-\d.,]+)\s*€"
TOTAL_RE = r"Totale contratto\s*\n?\s*([-\d.,]+)\s*€"
CONSUMPTION_LINE_RE = (r"Consumo\s+(rilevato|stimato)\s+dal\s+(\d{2}\.\d{2}\.\d{4})\s+al\s+(\d{2}\.\d{2}\.\d{4})"
                       r"\s*\(\d+\s+giorni\)\s*\n?\s*([-\d.,]+)\s*mc")
DEDUCTED_MC_RE = r"Consumi detratti già fatturati in acconto\s*\n?\s*([-\d.,]+)\s*mc"
BILLED_RE = r"Consumo fatturato\s*\(metri cubi\)\s*\n?\s*([-\d.,]+)\s*mc"

# summary lines every water bill has; others are kept when present
REQUIRED = ("quota_fissa_eur", "quota_acquedotto_eur", "quota_fognatura_eur", "quota_depurazione_eur")


def _name(label: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_") + "_eur"


class WaterParser:
    name = "water"
    version = 1
    utility = "water"
    unit = "mc"

    def parse_pages(self, pages: list[str]) -> ParseResult:
        result = ParseResult()
        text = "".join(pages)
        document_issue_date = issue_date(text)
        anchors = [m.start() for m in re.finditer(re.escape(ANCHOR), text)]
        for index, anchor in enumerate(anchors, start=1):
            start = max(0, text.rfind("Codice contratto", 0, anchor))
            billed = re.compile(BILLED_RE, FLAGS).search(text, anchor)
            if not billed:
                result.problems.append(f"section {index}: billed water consumption not found")
                continue
            period, problem = self.parse_block(text[start:billed.end()], billed)
            if period:
                period.issue_date = document_issue_date
                result.periods.append(period)
            else:
                result.problems.append(f"section {index}: {problem}")
        return result

    def parse_block(self, block: str, billed: re.Match) -> tuple[ParsedPeriod | None, str | None]:
        lines = re.findall(CONSUMPTION_LINE_RE, block, FLAGS)
        days = [(italian_date(a), italian_date(b)) for _, a, b, _ in lines]
        if not days or not all(a and b for a, b in days):
            return None, "water consumption period not found"
        start, end = min(a for a, _ in days), max(b for _, b in days)

        values: dict[str, ParsedValue] = {name: ParsedValue(None, "EUR") for name in REQUIRED}
        for label, amount in re.findall(SUMMARY_RE, block, FLAGS):
            values[_name(label)] = ParsedValue(italian_number(amount), "EUR")
        for name, pattern in (("acconti_detratti_eur", DEDUCTED_EUR_RE), ("iva_eur", VAT_RE)):
            match = re.search(pattern, block, FLAGS)
            if match:
                values[name] = ParsedValue(italian_number(match.group(1)), "EUR")
        for kind in ("rilevato", "stimato"):
            found = [italian_number(q) for k, _, _, q in lines if k.lower() == kind]
            if found:
                values[f"{kind}_mc"] = ParsedValue(sum(q or 0 for q in found), "mc")
        deducted = re.search(DEDUCTED_MC_RE, block, FLAGS)
        if deducted:
            values["detratti_mc"] = ParsedValue(italian_number(deducted.group(1)), "mc")

        total = re.search(TOTAL_RE, block, FLAGS)
        contract = re.search(CONTRACT_RE, block, FLAGS)
        return ParsedPeriod(
            utility=self.utility, layout=LAYOUT_2026, period_start=start, period_end=end,
            quantity=italian_number(billed.group(1)), unit=self.unit,
            total_eur=italian_number(total.group(1)) if total else None,
            supply_code=contract.group(1) if contract else None, values=values,
        ), None
