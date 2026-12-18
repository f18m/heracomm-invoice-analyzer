"""The bill parsers, on made-up bill texts."""

from datetime import date

import pytest

from conftest import GAS_PAGE, PDR, POD, WATER_CONTRACT, bill_2026, gas_bill, gas_bill_2026, legacy_bill, water_bill
from hera_analyzer.parsing.electricity import ElectricityParser, italian_number
from hera_analyzer.parsing.gas import GasParser
from hera_analyzer.parsing.water import WaterParser


def parse(*pages):
    """Run the electricity parser on these pages."""
    return ElectricityParser().parse_pages(list(pages))


def parse_gas(*pages):
    """Run the gas parser on these pages."""
    return GasParser().parse_pages(list(pages))


def test_legacy_layout():
    """Read an electricity bill in the legacy layout."""
    result = parse(legacy_bill(materia="1.234,56", totale="1.317,16"))
    (p,) = result.periods
    assert (p.utility, p.layout, p.unit, p.kind) == ("electricity", "legacy", "kWh", "usage")
    assert (p.period_start, p.period_end) == (date(2025, 1, 1), date(2025, 2, 28))
    assert (p.supply_code, p.issue_date) == (POD, date(2025, 3, 10))
    assert p.quantity == 350
    assert p.total_eur == pytest.approx(1317.16)
    assert p.values["f1_kwh"].value == 120
    assert p.values["f23_kwh"].value == 230
    assert p.values["materia_energia_eur"].value == pytest.approx(1234.56)
    assert p.values["materia_energia_eur"].unit == "EUR"
    assert p.missing == []


def test_2026_layout():
    """Read an electricity bill in the 2026 layout."""
    (p,) = parse(bill_2026()).periods
    assert p.layout == "hera_2026"
    assert p.period_start == date(2026, 3, 1)
    assert (p.supply_code, p.issue_date) == (POD, date(2026, 5, 15))
    assert p.quantity == 300
    assert p.values["materia_energia_eur"].value == pytest.approx(90)
    assert p.total_eur == pytest.approx(145)


def test_gas_2026_layout():
    """Read 2026-layout gas bills as gas.

    Seen on real bills from late 2025: no "Bolletta gas" header, so the electricity parser
    took them as cost-only electricity bills without a POD.
    """
    (p,) = parse_gas(*gas_bill_2026()).periods
    assert (p.utility, p.layout, p.unit, p.kind) == ("gas", "hera_2026", "Smc", "usage")
    assert (p.period_start, p.period_end) == (date(2026, 2, 1), date(2026, 2, 28))
    assert (p.supply_code, p.issue_date) == (PDR, date(2026, 3, 5))
    assert p.quantity == pytest.approx(17.267138)
    assert p.values["materia_gas_eur"].value == pytest.approx(11.29)
    assert p.values["trasporto_e_contatore_eur"].value == pytest.approx(8.76)
    assert p.values["imposte_e_iva_eur"].value == pytest.approx(4.41)
    assert p.total_eur == pytest.approx(24.91)
    assert p.missing == []
    assert parse(*gas_bill_2026()).periods == []


def test_nothing_consumed_means_no_consumption_cost_not_a_missing_one():
    """Take the consumption cost of a bill with nothing consumed as zero, not missing."""
    (p,) = parse_gas(*gas_bill_2026(consumed=False)).periods
    assert (p.kind, p.quantity) == ("usage", 0)
    assert p.values["materia_gas_eur"].value == 0
    assert p.missing == []


def test_electricity_2026_pages_are_not_gas():
    """Electricity 2026 pages are not gas."""
    assert parse_gas("Energia elettrica\npag.  1\n" + bill_2026()).periods == []
    assert len(parse("Energia elettrica\npag.  1\n" + bill_2026()).periods) == 1


def test_missing_cost_line_is_none_and_reported():
    """Leave a missing cost line as None and report it."""
    (p,) = parse(legacy_bill(oneri=None)).periods
    assert p.values["oneri_di_sistema_eur"].value is None
    assert p.missing == ["oneri_di_sistema_eur"]


def test_a_line_left_out_because_it_is_zero_counts_as_zero():
    """Take a left-out cost line as zero when the printed ones add up to the total.

    December 2022: system charges were zeroed by law and the bill printed no line for them.
    """
    (p,) = parse(legacy_bill(oneri=None, totale="131,85")).periods
    assert p.values["oneri_di_sistema_eur"].value == 0
    assert p.missing == []
    (p,) = parse(legacy_bill(oneri=None, materia=None, totale="90,60")).periods  # two lines missing: no guess
    assert p.missing == ["materia_energia_eur", "oneri_di_sistema_eur"]


def test_missing_total_is_reported_first():
    """Missing total is reported first."""
    (p,) = parse(legacy_bill(totale=None)).periods
    assert p.total_eur is None
    assert p.missing[0] == "total_eur"


def test_missing_supply_code_is_reported():
    """Missing supply code is reported."""
    (p,) = parse(legacy_bill(pod=None)).periods
    assert p.supply_code is None
    assert p.missing == ["supply_code"]


def test_issue_date_elsewhere_in_the_document_is_used():
    """Issue date elsewhere in the document is used."""
    cover = "Riepilogo\nData emissione 25.06.2018\n"
    (p,) = parse(cover, legacy_bill(issued=None)).periods
    assert p.issue_date == date(2018, 6, 25)


def test_cover_pages_before_the_first_period_are_not_a_section():
    """Cover pages before the first period are not a section."""
    cover = "Energia elettrica\nSintesi dei suoi contratti\nTotale da pagare 143,85 €\n"
    result = parse(cover, legacy_bill())
    assert len(result.periods) == 1
    assert result.problems == []


def test_combined_transport_and_system_charges_line():
    """Keep a combined transport and system charges line as one cost."""
    text = legacy_bill(trasporto=None, oneri=None).replace(
        "Totale imposte",
        "Spesa per il trasporto, la gestione del contatore ed oneri di sistema 52,10 €\nTotale imposte",
    )
    (p,) = parse(text).periods
    assert p.values["trasporto_e_oneri_eur"].value == pytest.approx(52.10)
    assert "trasporto_e_contatore_eur" not in p.values and "oneri_di_sistema_eur" not in p.values
    assert p.missing == []


def test_cost_only_section_is_an_adjustment():
    """Keep a section with a total but no consumption as an adjustment."""
    adjustment = (
        "Bolletta energia elettrica\nPeriodo: dal 01.01.2022 al 31.03.2023\n"
        f"POD (Punto di prelievo): {POD}\nAltre partite\n14,77 €\nTotale bolletta/contratto 16,25 €\n"
    )
    result = parse(legacy_bill(), adjustment)
    usage, adj = result.periods
    assert usage.kind == "usage"
    assert (adj.kind, adj.quantity, adj.total_eur, adj.values) == ("adjustment", None, pytest.approx(16.25), {})
    assert (adj.period_start, adj.period_end) == (date(2022, 1, 1), date(2023, 3, 31))
    assert adj.missing == [] and result.problems == []


def test_section_with_materia_but_no_consumption_is_a_problem():
    """Report a section with a consumption cost but no consumption."""
    text = (
        "Bolletta energia elettrica\nPeriodo: dal 01.01.2025 al 28.02.2025\n"
        "Spesa per la materia energia 61,25 €\nTotale bolletta/contratto 70,00 €\n"
    )
    result = parse(text)
    assert result.periods == []
    assert "consumption not found" in result.problems[0]


def test_gas_pages_are_skipped():
    """Gas pages are skipped."""
    result = parse(GAS_PAGE, legacy_bill())
    assert len(result.periods) == 1
    assert result.periods[0].quantity == 350


def test_section_of_another_utility_is_not_electricity():
    """Section of another utility is not electricity."""
    water = "Bolletta servizio idrico\nPeriodo: dal 01.01.2025 al 28.02.2025\nConsumo 30 m3\n"
    result = parse(legacy_bill(), water)
    assert len(result.periods) == 1 and result.problems == []


def test_two_periods_in_one_document():
    """Two periods in one document."""
    result = parse(legacy_bill(), "Dettaglio letture\n", legacy_bill(start="01.03.2025", end="30.04.2025"))
    assert [p.period_start.month for p in result.periods] == [1, 3]


def test_unrelated_document_yields_nothing():
    """Unrelated document yields nothing."""
    result = parse("Comunicazione ai clienti\nNessun importo\n")
    assert result.periods == [] and result.problems == []


def test_gas_bill():
    """Read a legacy gas bill that follows an electricity bill in the same PDF."""
    (p,) = parse_gas(legacy_bill(), gas_bill(materia="1.060,00", totale="1.099,00")).periods
    assert (p.utility, p.unit, p.layout, p.kind) == ("gas", "Smc", "legacy", "usage")
    assert (p.supply_code, p.issue_date) == (PDR, date(2025, 3, 10))
    assert (p.period_start, p.period_end, p.quantity) == (date(2025, 1, 1), date(2025, 2, 28), 80)
    assert p.values["materia_gas_eur"].value == pytest.approx(1060)
    assert p.values["oneri_di_sistema_eur"].value == pytest.approx(5)
    assert p.total_eur == pytest.approx(1099)
    assert p.missing == []


def test_gas_bill_with_combined_transport_line():
    """Read a gas bill whose transport and system charges are one line."""
    (p,) = parse_gas(gas_bill(combined=True)).periods
    assert p.values["trasporto_e_oneri_eur"].value == pytest.approx(15)
    assert p.missing == []


def test_gas_parser_ignores_electricity_only_documents():
    """Gas parser ignores electricity only documents."""
    result = parse_gas("Energia elettrica\n", legacy_bill())
    assert result.periods == [] and result.problems == []


@pytest.mark.parametrize("text, expected", [("1.234,56", 1234.56), ("-12,5", -12.5), ("350", 350.0), ("abc", None)])
def test_italian_number(text, expected):
    """Convert Italian-formatted numbers, and refuse what is not one."""
    assert italian_number(text) == expected


def parse_water(pages):
    """Run the water parser on these pages."""
    return WaterParser().parse_pages(pages)


def test_water_first_bill():
    """Read the first water bill of a contract, with nothing to net out."""
    (p,) = parse_water(water_bill(first=True)).periods
    assert (p.utility, p.unit, p.kind, p.supply_code) == ("water", "mc", "usage", WATER_CONTRACT)
    assert (p.period_start, p.period_end, p.issue_date) == (date(2025, 7, 1), date(2025, 8, 21), date(2025, 8, 27))
    assert (p.quantity, p.total_eur) == (18, pytest.approx(44.11))
    assert (p.values["rilevato_mc"].value, p.values["stimato_mc"].value) == (15, 3)
    assert p.values["quota_acquedotto_eur"].value == pytest.approx(14.15)
    assert "acconti_detratti_eur" not in p.values and "detratti_mc" not in p.values
    assert p.missing == []


def test_water_bill_nets_out_the_previous_estimate():
    """Read a water bill that deducts the previous estimate as a net period.

    From the second bill on, the quantity and total are net, and the period starts where
    the deducted estimate started.
    """
    (p,) = parse_water(water_bill()).periods
    assert (p.period_start, p.period_end) == (date(2025, 8, 11), date(2025, 10, 20))
    assert p.quantity == 19
    assert p.values["detratti_mc"].value == -3
    assert p.values["acconti_detratti_eur"].value == pytest.approx(-6.59)
    eur = sum(v.value for v in p.values.values() if v.unit == "EUR")
    assert eur == pytest.approx(p.total_eur)  # the waste bill that follows is not counted
    mc = sum(v.value for v in p.values.values() if v.unit == "mc")
    assert mc == pytest.approx(p.quantity)


def test_water_missing_summary_line_is_reported():
    """Water missing summary line is reported."""
    pages = water_bill()
    pages[1] = pages[1].replace("Riepilogo quota fognatura\n7,20 €\n", "")
    (p,) = parse_water(pages).periods
    assert p.missing == ["quota_fognatura_eur"]


def test_water_without_consumption_is_a_problem_not_a_period():
    """Water without consumption is a problem not a period."""
    pages = water_bill(with_waste=False)
    pages[1] = pages[1].split("Sintesi consumi fatturati")[0]
    result = parse_water(pages)
    assert result.periods == [] and result.problems == ["section 1: billed water consumption not found"]


def test_other_parsers_leave_water_bills_and_water_leaves_theirs():
    """Other parsers leave water bills and water leaves theirs."""
    pages = water_bill()
    assert parse(*pages).periods == [] and parse_gas(*pages).periods == []
    for other in ([legacy_bill(), GAS_PAGE], gas_bill_2026(), [bill_2026()]):
        assert parse_water(other).periods == [] and parse_water(other).problems == []
