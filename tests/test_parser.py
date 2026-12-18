from datetime import date

import pytest
from conftest import GAS_PAGE, bill_2026, legacy_bill

from hera_analyzer.parsing.electricity import ElectricityParser, italian_number


def parse(*pages):
    return ElectricityParser().parse_pages(list(pages))


def test_legacy_layout():
    result = parse(legacy_bill(materia="1.234,56", totale="1.317,16"))
    (p,) = result.periods
    assert (p.utility, p.layout, p.unit) == ("electricity", "legacy", "kWh")
    assert (p.period_start, p.period_end) == (date(2025, 1, 1), date(2025, 2, 28))
    assert p.quantity == 350
    assert p.total_eur == pytest.approx(1317.16)
    assert p.values["f1_kwh"].value == 120
    assert p.values["f23_kwh"].value == 230
    assert p.values["materia_energia_eur"].value == pytest.approx(1234.56)
    assert p.values["materia_energia_eur"].unit == "EUR"
    assert p.missing == []


def test_2026_layout():
    (p,) = parse(bill_2026()).periods
    assert p.layout == "hera_2026"
    assert p.period_start == date(2026, 3, 1)
    assert p.quantity == 300
    assert p.values["materia_energia_eur"].value == pytest.approx(90)
    assert p.total_eur == pytest.approx(145)


def test_missing_cost_line_is_none_and_reported():
    (p,) = parse(legacy_bill(oneri=None)).periods
    assert p.values["oneri_di_sistema_eur"].value is None
    assert p.missing == ["oneri_di_sistema_eur"]


def test_missing_total_is_reported_first():
    (p,) = parse(legacy_bill(totale=None)).periods
    assert p.total_eur is None
    assert p.missing[0] == "total_eur"


def test_gas_pages_are_skipped():
    result = parse(GAS_PAGE, legacy_bill())
    assert len(result.periods) == 1
    assert result.periods[0].quantity == 350


def test_two_periods_in_one_document():
    result = parse(legacy_bill(), "Dettaglio letture\n", legacy_bill(start="01.03.2025", end="30.04.2025"))
    assert [p.period_start.month for p in result.periods] == [1, 3]


def test_section_without_consumption_is_a_problem_not_a_period():
    text = "Bolletta energia elettrica\nPeriodo: dal 01.01.2025 al 28.02.2025\nTotale bolletta/contratto 10,00 €\n"
    result = parse(text)
    assert result.periods == []
    assert "consumption not found" in result.problems[0]


def test_unrelated_document_yields_nothing():
    result = parse("Comunicazione ai clienti\nNessun importo\n")
    assert result.periods == [] and result.problems == []


@pytest.mark.parametrize("text, expected", [("1.234,56", 1234.56), ("-12,5", -12.5), ("350", 350.0), ("abc", None)])
def test_italian_number(text, expected):
    assert italian_number(text) == expected
