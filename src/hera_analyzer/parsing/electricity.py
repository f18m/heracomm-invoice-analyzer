"""Hera electricity bills ("Bolletta energia elettrica").

Two layouts are known: the legacy one ("Periodo: dal ... al ...") and the one used
from late 2025 ("Periodo oggetto di fatturazione: dal ... al ...").
"""

from __future__ import annotations

import re

from hera_analyzer.models import Utility
from hera_analyzer.parsing import ParsedValue
from hera_analyzer.parsing.hera import (  # noqa: F401  (re-exported for callers and tests)
    GAS_HEADER,
    LAYOUT_2026,
    LEGACY,
    HeraBillParser,
    detect_layout,
    is_gas_page,
    italian_number,
)

ELECTRICITY_MARKERS = (
    "Bolletta energia elettrica",
    "Energia elettrica",
    "Scontrino dell’energia",  # noqa: RUF001 (the bill prints a typographic apostrophe)
    "Scontrino dell'energia",
)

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

# "POD (Punto di prelievo): IT001E12345678" (legacy), "Punto di prelievo (POD):\nIT001E12345678" (2026)
SUPPLY_RE = [
    r"POD\s*\(Punto di prelievo\)\s*:?\s*(IT\w{12,14})",
    r"Punto di prelievo\s*\(POD\)\s*:?\s*(IT\w{12,14})",
]


class ElectricityParser(HeraBillParser):
    """Reads electricity bills, both layouts."""

    name = "electricity"
    # 2: sections start at a billing period (no spurious cover section), supply POD,
    #    issue date, cost-only adjustment sections
    # 3: leaves 2026-layout gas bills (no "Bolletta gas" header) to the gas parser
    # 4: the supplier's part of the cost (acconti_materia_eur, vendita_eur)
    version = 4
    utility = Utility.ELECTRICITY
    unit = "kWh"
    cost_re = COST_RE
    consumption_re = CONSUMPTION_RE
    supply_re = SUPPLY_RE
    materia_line = "materia_energia_eur"

    def is_own_page(self, page: str) -> bool:
        """Tell whether a page belongs to an electricity bill: every page but the gas ones."""
        return not is_gas_page(page)

    def is_own_section(self, text: str) -> bool:
        """Tell whether a section is an electricity bill.

        A section of another utility not recognised as such (e.g. water) is not ours.
        """
        return any(marker in text for marker in ELECTRICITY_MARKERS)

    def consumption_values(self, match: re.Match[str]) -> tuple[float | None, dict[str, ParsedValue]]:
        """Read F1, F2+F3 and the total kWh; the total is the period's quantity."""
        f1, f23, total = (italian_number(match.group(i)) for i in (1, 2, 3))
        return total, {"f1_kwh": ParsedValue(f1, "kWh"), "f23_kwh": ParsedValue(f23, "kWh")}
