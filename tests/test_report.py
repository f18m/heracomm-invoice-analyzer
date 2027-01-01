"""The HTML report page. All data is made up."""

import json
import re
from datetime import UTC, date, datetime

import pytest

from conftest import bill_2026, flat_bill, gas_bill_2026, import_bills, legacy_bill, make_pdf, water_bill
from hera_analyzer import PROJECT_URL, __version__
from hera_analyzer.report import PAGE, ReportWriter, SupplyReportBuilder, week_bounds


def page_data(path):
    """Return the JSON a written report page embeds."""
    html = path.read_text(encoding="utf-8")
    found = re.search(r'<script id="report-data" type="application/json">(.*?)</script>', html, re.S)
    return json.loads(found.group(1))


@pytest.fixture
def four_years(conn, data, tmp_path):
    """Electricity at 10 kWh and €2 a day in 2022-2024, then 9 kWh and €2.25 a day in the first half of 2025."""
    bills = [flat_bill(date(y, 1, 1), date(y, 12, 31)) for y in (2022, 2023, 2024)]
    bills.append(flat_bill(date(2025, 1, 1), date(2025, 6, 30), kwh_per_day=9.0, eur_per_day=2.25))
    import_bills(conn, data, tmp_path / "in", bills)
    (report,) = ReportWriter(conn).reports()
    return report


def test_the_page_says_what_wrote_it_and_when(conn, data, tmp_path):
    """Show hera's version, the time the page was written and a link to the project."""
    import_bills(conn, data, tmp_path, [legacy_bill()])
    written_at = datetime(2026, 12, 20, 9, 5, tzinfo=UTC)
    written = ReportWriter(conn, now=lambda: written_at).write(tmp_path / "report")
    local = written_at.astimezone().strftime("%Y-%m-%d %H:%M")  # the page shows the server's local time

    assert [p.name for p in written] == [PAGE]
    html = written[0].read_text(encoding="utf-8")
    assert f'<meta name="generator" content="hera {__version__}">' in html
    assert f"hera</a> {__version__} on {local}" in html
    assert f'href="{PROJECT_URL}"' in html


def test_weeks_are_always_the_52_of_the_calendar_year():
    """Number the weeks from 1 January, with week 52 running to 31 December."""
    assert week_bounds(2025, 1) == (date(2025, 1, 1), date(2025, 1, 7))
    assert week_bounds(2025, 52) == (date(2025, 12, 24), date(2025, 12, 31))
    assert week_bounds(2024, 52) == (date(2024, 12, 23), date(2024, 12, 31))  # a leap year's week 52 has 9 days


def test_every_year_has_52_weeks_even_when_billed_in_part(four_years):
    """Give every year 52 weeks, with None for the weeks no bill covers."""
    year = four_years.years[2025]
    assert len(year.quantity) == len(year.days) == len(year.length) == 52
    assert year.quantity[0] == 63.0 and year.days[0] == 7
    assert year.quantity[30:] == [None] * 22  # July to December not billed yet
    assert year.days[25] == 6 and year.length[25] == 7  # week 26 (25 June - 1 July) is billed in part
    assert (year.last_day, year.days_billed, year.days_in_year) == ("2025-06-30", 181, 365)
    assert (year.quantity_total, year.cost_total) == (1629.0, 407.25)
    assert sum(four_years.years[2024].length) == 366


def test_baseline_of_the_last_three_years(four_years):
    """Compare the billed days with the same days of the three complete years before."""
    baseline = four_years.baselines[2025]["3"]
    assert baseline.years == [2022, 2023, 2024]
    assert baseline.mean[0] == 70.0 and baseline.low[0] == baseline.high[0] == 70.0
    assert baseline.mean[51] == 80.0  # 8 days in 2025's week 52, at 10 kWh a day
    assert baseline.same_days[25] == 60.0 and baseline.same_days[30] is None

    comparison = baseline.comparison
    assert (comparison.until, comparison.weeks) == ("2025-06-30", 26)
    assert (comparison.quantity, comparison.baseline_quantity, comparison.change_pct) == (1629.0, 1810.0, -10.0)
    assert (comparison.cost, comparison.baseline_cost, comparison.cost_change_eur) == (407.25, 362.0, 45.25)


def test_latest_year_heads_for_the_baseline_at_its_own_pace(four_years):
    """Estimate the latest year's unbilled days from the baseline, scaled by the year's pace so far."""
    projection = four_years.baselines[2025]["3"].projection
    # billed: 181 days at 9 kWh; the other 184 days at the baseline's 10 kWh, times 0.9
    assert (projection.billed_quantity, projection.estimated_days) == (1629.0, 184)
    assert (projection.estimated_quantity, projection.quantity) == (1656.0, 3285.0)
    assert (projection.baseline_quantity, projection.change_pct) == (3650.0, -10.0)
    assert projection.cost == 821.25  # at 2025's own price, €0.25 a kWh
    assert projection.expected[0] == 0.0 and projection.expected[25] == 9.0 and projection.expected[51] == 72.0
    assert sum(projection.expected) == projection.estimated_quantity


def test_no_estimate_for_earlier_or_fully_billed_years(four_years, conn, data, tmp_path):
    """Estimate only the latest year, and only while it is not fully billed."""
    assert four_years.baselines[2024]["3"].projection is None  # not the latest year
    import_bills(conn, data, tmp_path / "rest", [flat_bill(date(2025, 7, 1), date(2025, 12, 31), kwh_per_day=9.0)])
    (report,) = ReportWriter(conn).reports()
    assert report.baselines[2025]["3"].projection is None  # 2025 now fully billed


def test_baseline_choices_take_the_previous_or_all_complete_years(four_years):
    """Offer the previous complete year and all of them, besides the last three."""
    assert four_years.baselines[2025]["1"].years == [2024]
    assert four_years.baselines[2025]["all"].years == [2022, 2023, 2024]
    assert four_years.baselines[2023]["3"].years == [2022]
    assert four_years.baselines[2022]["3"] is None  # nothing earlier to compare with


def test_a_year_billed_in_part_is_no_baseline(conn, data, tmp_path):
    """Leave out of the baselines a year with less than 90% of its days billed."""
    import_bills(
        conn,
        data,
        tmp_path / "in",
        [flat_bill(date(2023, 7, 1), date(2023, 12, 31)), flat_bill(date(2024, 1, 1), date(2024, 12, 31))],
    )
    (report,) = ReportWriter(conn).reports()
    assert [(t.year, t.complete) for t in report.totals] == [(2023, False), (2024, True)]
    assert report.baselines[2024]["all"] is None


def test_no_comparison_over_five_weeks_or_fewer(conn, data, tmp_path):
    """Give no comparison for a year billed over 5 weeks or fewer: it would not be reliable."""
    bills = [flat_bill(date(y, 1, 1), date(y, 12, 31)) for y in (2023, 2024)]
    bills.append(flat_bill(date(2025, 1, 1), date(2025, 2, 4)))  # 35 days: weeks 1-5
    bills.append(flat_bill(date(2026, 1, 1), date(2026, 2, 11)))  # 42 days: weeks 1-6
    import_bills(conn, data, tmp_path / "in", bills)
    (report,) = ReportWriter(conn).reports()

    few = report.baselines[2025]["1"]
    assert (few.years, few.compared_weeks, few.comparison) == ([2024], 5, None)
    enough = report.baselines[2026]["1"]
    assert (enough.compared_weeks, enough.comparison.weeks, enough.comparison.change_pct) == (6, 6, 0.0)


def test_baseline_spread_of_years():
    """Draw the band from the lowest to the highest earlier year, and average them for the line."""
    from hera_analyzer.report import YearWeeks

    def year(y, per_day):
        """A year billed every day at this usage per day."""
        days = [7] * 51 + [8]
        quantity = [per_day * d for d in days]
        none = [None] * 52
        return YearWeeks(y, quantity, none, days, days, [""] * 52, f"{y}-12-31", 365, 365, sum(quantity), None, 0)

    baseline = SupplyReportBuilder.baseline(year(2025, 10), [year(2023, 8), year(2024, 12)])
    assert (baseline.low[0], baseline.mean[0], baseline.high[0]) == (56.0, 70.0, 84.0)
    assert baseline.comparison.change_pct == 0.0
    assert baseline.comparison.cost is None  # no cost known: no cost comparison


def test_one_page_has_a_tab_per_supply_in_utility_order(conn, data, tmp_path):
    """Put every supply in the one page, electricity first, named by utility."""
    from conftest import gas_bill

    import_bills(conn, data, tmp_path / "in", [gas_bill(), legacy_bill()])
    (page,) = ReportWriter(conn).write(tmp_path / "report")
    supplies = page_data(page)["supplies"]
    assert [(s["utility"], s["title"], s["unit"]) for s in supplies] == [
        ("electricity", "Electricity", "kWh"),
        ("gas", "Gas", "Smc"),
    ]
    assert page_data(page)["baselines"] == ["1", "3", "all"]


def test_labels_cannot_break_out_of_the_page(conn, data, tmp_path):
    """Escape a label that looks like markup, so it cannot end the page's script."""
    import_bills(conn, data, tmp_path / "in", [legacy_bill()])
    conn.execute("UPDATE supplies SET label = ?", ("</script><b>x",))
    conn.commit()
    (page,) = ReportWriter(conn).write(tmp_path / "report")
    html = page.read_text(encoding="utf-8")
    assert "</script><b>" not in html
    assert page_data(page)["supplies"][0]["name"] == "</script><b>x"


def test_old_pages_are_removed_and_nothing_else(conn, data, tmp_path):
    """Remove the per-supply pages of older versions, and leave other files alone."""
    import_bills(conn, data, tmp_path / "in", [legacy_bill()])
    out = tmp_path / "report"
    old = out / "electricity_Casa"
    old.mkdir(parents=True)
    (old / "consumi_settimanali.html").write_text("old")
    (old / "consumi_annuali.html").write_text("old")
    kept = out / "electricity_Mare"
    kept.mkdir()
    (kept / "consumi_annuali.html").write_text("old")
    (kept / "notes.txt").write_text("mine")
    (out / "other").mkdir()
    (out / "other" / "consumi_annuali.html").write_text("not hera's folder")

    ReportWriter(conn).write(out)
    assert not old.exists()
    assert sorted(p.name for p in kept.iterdir()) == ["notes.txt"]
    assert (out / "other" / "consumi_annuali.html").exists()
    assert (out / PAGE).is_file()


def test_nothing_is_written_without_billed_usage(conn, tmp_path):
    """Write no page when no supply has billed consumption."""
    assert ReportWriter(conn).write(tmp_path / "report") == []
    assert not (tmp_path / "report").exists()


def yearly_prices(conn):
    """Return (utility, year, average price, bills) for every supply's year."""
    return [
        (r.utility, year, w.purchase_price, w.purchase_bills)
        for r in ReportWriter(conn).reports()
        for year, w in r.years.items()
    ]


def test_average_price_is_of_the_energy_alone_weighted_by_usage(conn, data, tmp_path):
    """Divide what the year's bills charge for the energy itself by the energy bought, large bills counting more."""
    small = legacy_bill("01.01.2025", "31.01.2025", "0", "100", "100", materia="40,00", totale="100,00")
    large = legacy_bill("01.02.2025", "28.02.2025", "0", "900", "900", materia="90,00", totale="300,00")
    import_bills(conn, data, tmp_path / "in", [small, large])
    # (40 + 90) / (100 + 900); the mean of the two prices would be 0.25, the whole cost per kWh 0.40
    assert yearly_prices(conn) == [("electricity", 2025, 0.13, 2)]


def test_average_price_takes_off_the_estimates_already_charged(conn, data, tmp_path):
    """Subtract "Acconti spesa per la materia energia": the billed kWh are net of them too."""
    import_bills(conn, data, tmp_path / "in", [legacy_bill(materia="100,00", acconti="-30,00")])
    assert yearly_prices(conn) == [("electricity", 2025, 0.2, 1)]  # 70 EUR for 350 kWh


def test_average_price_on_2026_bills_is_the_suppliers_part(conn, data, tmp_path):
    """Use the per-unit "di cui spesa per la vendita", not the network's part nor the monthly fee."""
    make_pdf(tmp_path / "in" / "gas.pdf", gas_bill_2026())
    import_bills(conn, data, tmp_path / "in", [bill_2026()])
    # 66 EUR for 300 kWh; 8.29 EUR for 17.267138 Smc
    assert yearly_prices(conn) == [("electricity", 2026, 0.22, 1), ("gas", 2026, 0.4801, 1)]


def test_average_price_of_water_is_on_the_volume_before_deductions(conn, data, tmp_path):
    """Divide "quota acquedotto" by the measured and estimated volume, which it is charged on."""
    make_pdf(tmp_path / "in" / "water.pdf", water_bill())
    import_bills(conn, data, tmp_path / "in", [])
    # 17.28 EUR for 16 + 6 mc, though the bill nets 3 mc out of its total
    assert yearly_prices(conn) == [("water", 2025, 0.7855, 1)]


def test_average_price_splits_a_bill_across_two_years(conn, data, tmp_path):
    """Count a bill across two years in each, for its days there, and a copy of a bill once."""
    across = legacy_bill("17.12.2024", "15.01.2025", "0", "300", "300", materia="60,00")
    later = legacy_bill("16.01.2025", "31.01.2025", "0", "150", "150", materia="60,00")
    make_pdf(tmp_path / "in" / "copy.pdf", ["Copia conforme\n", later])
    import_bills(conn, data, tmp_path / "in", [across, later])
    # 2025: 15 of 30 days of the first bill (30 EUR, 150 kWh), and the second
    assert yearly_prices(conn) == [("electricity", 2024, 0.2, 1), ("electricity", 2025, 0.3, 2)]


def test_the_standalone_page_loads_nothing(conn, data, tmp_path):
    """Hold the charts' library in the page, and ask nothing of a server."""
    import_bills(conn, data, tmp_path / "in", [legacy_bill()])
    (page,) = ReportWriter(conn).write(tmp_path / "report")
    html = page.read_text(encoding="utf-8")
    assert "plotly.js (basic - minified) v2" in html
    assert not re.search(r"<(?:script|img|link)[^>]*\s(?:src|href)=", html)
    assert "Download for offline view" not in html  # that button needs the server
