"""Hera gas bills ("Bolletta gas").

Gas bills come inside the same PDFs as electricity bills, on pages headed "Bolletta gas".
Only the legacy layout is known; its cost lines mirror the electricity ones.
"""
from __future__ import annotations

from hera_analyzer.parsing.hera import GAS_HEADER, LAYOUT_2026, LEGACY, HeraBillParser

_LEGACY_COSTS = {
    "materia_gas_eur": r"Spesa per la materia gas naturale\s+([-\d.,]+)\s*€",
    "trasporto_e_contatore_eur": r"Spesa per il trasporto e la gestione del contatore\s+([-\d.,]+)\s*€",
    "oneri_di_sistema_eur": r"Spesa per oneri di sistema\s+([-\d.,]+)\s*€",
    "imposte_e_iva_eur": r"Totale imposte e IVA\s+([-\d.,]+)\s*€",
    "totale": r"Totale bolletta/contratto\s+([-\d.,]+)\s*€",
}

# no gas bill in the 2026 layout has been seen yet: try the legacy lines
COST_RE = {LEGACY: _LEGACY_COSTS, LAYOUT_2026: _LEGACY_COSTS}

# billed consumption in standard cubic metres
CONSUMPTION_RE = {
    LEGACY: [r"Consumo fatturato\s*\(Standard metri cubi\)\s*([-\d.,]+)\s*Smc"],
}

# "PDR (Punto di riconsegna): 01234567890123"
SUPPLY_RE = [r"PDR\s*\(Punto di riconsegna\)\s*:?\s*(\d{14})"]


class GasParser(HeraBillParser):
    name = "gas"
    version = 1
    utility = "gas"
    unit = "Smc"
    cost_re = COST_RE
    consumption_re = CONSUMPTION_RE
    supply_re = SUPPLY_RE
    materia_line = "materia_gas_eur"

    def is_own_page(self, page: str) -> bool:
        return GAS_HEADER in page
