"""Hera gas bills ("Bolletta gas").

Legacy gas bills come inside the same PDFs as electricity bills, on pages headed "Bolletta
gas", with cost lines that mirror the electricity ones. From late 2025 (layout hera_2026)
gas comes in its own PDF, every page headed "Gas" and its page number; its "Scontrino
dell'energia" has a consumption quota, a fixed quota, other items, and taxes.
"""

from __future__ import annotations

from hera_analyzer.models import Utility
from hera_analyzer.parsing.hera import LAYOUT_2026, LEGACY, HeraBillParser, is_gas_page

_LEGACY_COSTS = {
    "materia_gas_eur": r"Spesa per la materia gas naturale\s+([-\d.,]+)\s*€",
    "trasporto_e_contatore_eur": r"Spesa per il trasporto e la gestione del contatore\s+([-\d.,]+)\s*€",
    "oneri_di_sistema_eur": r"Spesa per oneri di sistema\s+([-\d.,]+)\s*€",
    "imposte_e_iva_eur": r"Totale imposte e IVA\s+([-\d.,]+)\s*€",
    "totale": r"Totale bolletta/contratto\s+([-\d.,]+)\s*€",
}

# Network and system charges are inside the two quotas ("di cui spesa per la rete e gli
# oneri generali di sistema"): the bill has no separate line for them.
_2026_COSTS = {
    "materia_gas_eur": r"Quota per consumi\s+[-\d.,]+\s*Smc\s+([-\d.,]+)\s*€",
    "trasporto_e_contatore_eur": r"Quota fissa\s+[-\d.,]+\s*mes[ei]\s+([-\d.,]+)\s*€",
    "imposte_e_iva_eur": r"Accise e IVA\s+([-\d.,]+)\s*€",
    "totale": r"Totale bolletta\s+([-\d.,]+)\s*€",
}

COST_RE = {LEGACY: _LEGACY_COSTS, LAYOUT_2026: _2026_COSTS}

# billed consumption in standard cubic metres
CONSUMPTION_RE = {
    LEGACY: [r"Consumo fatturato\s*\(Standard metri cubi\)\s*([-\d.,]+)\s*Smc"],
    LAYOUT_2026: [
        r"Consumo fatturato\s*\(Standard metri cubi\)\s*([-\d.,]+)\s*Smc",
        r"Consumo totale fatturato del periodo:\s*([-\d.,]+)\s*Smc",
    ],
}

# "PDR (Punto di riconsegna): 01234567890123" (legacy), "Punto di riconsegna (PDR):\n0123..." (2026)
SUPPLY_RE = [r"PDR\s*\(Punto di riconsegna\)\s*:?\s*(\d{14})", r"Punto di riconsegna\s*\(PDR\)\s*:?\s*(\d{14})"]


class GasParser(HeraBillParser):
    """Reads gas bills, both layouts."""

    name = "gas"
    # 2: the 2026 layout
    # 3: the supplier's part of the cost (acconti_materia_eur, vendita_eur)
    version = 3
    utility = Utility.GAS
    unit = "Smc"
    cost_re = COST_RE
    consumption_re = CONSUMPTION_RE
    supply_re = SUPPLY_RE
    materia_line = "materia_gas_eur"

    def is_own_page(self, page: str) -> bool:
        """Tell whether a page belongs to a gas bill."""
        return is_gas_page(page)
