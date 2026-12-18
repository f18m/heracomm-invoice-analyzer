"""Extraction tests on hand-written text shaped like the two Hera layouts the regexes target.

These check the regex wiring and the handling of missing values; they are not a
substitute for fixtures taken from real (anonymised) bills.
"""
from datetime import datetime

import pytest

from step1_invoice_analyzer import InvoiceAnalyzer

LEGACY_TEXT = """Bolletta energia elettrica
Periodo: dal 01.01.2025 al 28.02.2025
Consumo fatturato (Chilowatt orari) 120 230 350 kWh
Spesa per la materia energia 1.234,56 €
Spesa per il trasporto e la gestione del contatore 40,10 €
Spesa per oneri di sistema 12,00 €
Totale imposte e IVA 30,50 €
Totale bolletta/contratto 1.317,16 €
"""


def extract(text):
    analyzer = InvoiceAnalyzer()
    return analyzer._InvoiceAnalyzer__estrai_dati_da_sotto_bolletta('bill.pdf', text)


def test_legacy_layout_fields():
    d = extract(LEGACY_TEXT)
    assert d['periodo_inizio'] == datetime(2025, 1, 1)
    assert d['periodo_fine'] == datetime(2025, 2, 28)
    assert d['numero_giorni'] == 59
    assert (d['consumo_f1_kwh'], d['consumo_f23_kwh'], d['consumo_totale_kwh']) == (120, 230, 350)
    assert d['materia_energia_eur'] == pytest.approx(1234.56)
    assert d['totale_bolletta_eur'] == pytest.approx(1317.16)


def test_missing_cost_line_is_none_not_zero(capsys):
    text = LEGACY_TEXT.replace('Spesa per oneri di sistema 12,00 €\n', '')
    d = extract(text)
    assert d['oneri_di_sistema_eur'] is None
    assert d['totale_bolletta_eur'] == pytest.approx(1317.16)
    assert 'oneri_di_sistema' in capsys.readouterr().out


def test_2026_layout_is_detected_and_parsed():
    text = """Bolletta energia elettrica
Periodo oggetto di fatturazione: dal 01.03.2026 al 30.04.2026
Consumo fatturato (Chilowatt orari) 100 200 300
Quota per consumi 300 kWh 90,00 €
Quota fissa e quota potenza 2 mesi 25,00 €
3 kW per 2 mesi 10,00 €
Accise e IVA 20,00 €
Totale bolletta 145,00 €
"""
    d = extract(text)
    assert d['periodo_inizio'] == datetime(2026, 3, 1)
    assert d['consumo_totale_kwh'] == 300
    assert d['materia_energia_eur'] == pytest.approx(90)
    assert d['totale_bolletta_eur'] == pytest.approx(145)


def test_text_without_period_is_rejected():
    assert extract(LEGACY_TEXT.replace('Periodo: dal 01.01.2025 al 28.02.2025\n', '')) is None
