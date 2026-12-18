"""Daily, weekly and yearly usage built from the billed periods. All data is made up."""

from datetime import date

import pytest

from conftest import PDR, POD, POD_2, flat_bill, gas_bill, import_bills, make_pdf
from hera_analyzer.analysis import DailyUsage
from hera_analyzer.importer import Importer

YEAR_2025 = [  # six back-to-back bimonthly bills
    (date(2025, 1, 1), date(2025, 2, 28)),
    (date(2025, 3, 1), date(2025, 4, 30)),
    (date(2025, 5, 1), date(2025, 6, 30)),
    (date(2025, 7, 1), date(2025, 8, 31)),
    (date(2025, 9, 1), date(2025, 10, 31)),
    (date(2025, 11, 1), date(2025, 12, 31)),
]


def weekly(conn):
    """Return the rows of v_weekly_usage, oldest week first."""
    return [dict(r) for r in conn.execute("SELECT * FROM v_weekly_usage ORDER BY year, week")]


def test_fully_billed_year_counts_every_day(conn, data, tmp_path):
    """Fully billed year counts every day."""
    import_bills(conn, data, tmp_path / "in", [flat_bill(s, e) for s, e in YEAR_2025])
    weeks = weekly(conn)
    assert len(weeks) == 52
    assert sum(w["days_covered"] for w in weeks) == 365
    assert sum(w["quantity"] for w in weeks) == pytest.approx(3650)
    assert sum(w["cost_eur"] for w in weeks) == pytest.approx(730)
    year = conn.execute("SELECT * FROM v_yearly_usage").fetchone()
    assert (year["year"], year["days_covered"], year["coverage_pct"]) == (2025, 365, pytest.approx(100))
    assert year["quantity"] == pytest.approx(3650)


def test_leap_year_counts_366_days(conn, data, tmp_path):
    """Leap year counts 366 days."""
    import_bills(
        conn,
        data,
        tmp_path / "in",
        [flat_bill(date(2024, 1, 1), date(2024, 6, 30)), flat_bill(date(2024, 7, 1), date(2024, 12, 31))],
    )
    year = conn.execute("SELECT * FROM v_yearly_usage").fetchone()
    assert year["days_covered"] == 366
    assert year["quantity"] == pytest.approx(3660)


def test_week_split_between_two_bills_sums_both(conn, data, tmp_path):
    """Week split between two bills sums both."""
    import_bills(
        conn,
        data,
        tmp_path / "in",
        [flat_bill(date(2025, 1, 1), date(2025, 1, 10), 10), flat_bill(date(2025, 1, 11), date(2025, 1, 31), 20)],
    )
    week2 = weekly(conn)[1]
    assert (week2["week"], week2["week_start"], week2["week_end"]) == (2, "2025-01-08", "2025-01-14")
    assert (week2["days_covered"], week2["periods"]) == (7, 2)
    assert week2["quantity"] == pytest.approx(3 * 10 + 4 * 20)


def test_last_week_absorbs_31_december(conn, data, tmp_path):
    """Count 31 December in the year's last week."""
    import_bills(conn, data, tmp_path / "in", [flat_bill(s, e) for s, e in YEAR_2025])
    last = weekly(conn)[-1]
    assert (last["week"], last["week_start"], last["week_end"], last["days_covered"]) == (
        52,
        "2025-12-24",
        "2025-12-31",
        8,
    )
    assert last["quantity_per_day"] == pytest.approx(10)


def test_bill_across_new_year_is_split_between_years(conn, data, tmp_path):
    """Bill across new year is split between years."""
    import_bills(conn, data, tmp_path / "in", [flat_bill(date(2024, 12, 1), date(2025, 1, 31))])
    per_year = dict(conn.execute("SELECT year, days_covered FROM v_yearly_usage").fetchall())
    assert per_year == {2024: 31, 2025: 31}


def test_overlapping_bills_add_up(conn, data, tmp_path):
    # the second bill bills February-April net of the first one's estimate: both count
    """Overlapping bills add up."""
    import_bills(
        conn,
        data,
        tmp_path / "in",
        [flat_bill(date(2025, 2, 1), date(2025, 3, 31), 10), flat_bill(date(2025, 2, 1), date(2025, 4, 30), 30)],
    )
    daily = conn.execute("SELECT SUM(quantity), COUNT(*), SUM(periods) FROM v_daily_usage").fetchone()
    assert tuple(daily) == (pytest.approx(59 * 10 + 89 * 30), 89, 59 * 2 + 30)
    year = conn.execute("SELECT * FROM v_yearly_usage").fetchone()
    assert (year["days_covered"], year["quantity"]) == (89, pytest.approx(59 * 10 + 89 * 30))
    week6 = weekly(conn)[5]  # 5-11 February, covered by both bills
    assert (week6["days_covered"], week6["periods"], week6["quantity_per_day"]) == (7, 2, pytest.approx(40))


def test_same_bill_from_two_files_counts_once(conn, data, tmp_path):
    """Same bill from two files counts once."""
    bill = flat_bill(date(2025, 1, 1), date(2025, 1, 31))
    make_pdf(tmp_path / "in" / "a.pdf", [bill])
    make_pdf(tmp_path / "in" / "b.pdf", ["Copia conforme\n", bill])  # other bytes, same bill
    Importer(conn, data).import_paths([tmp_path / "in"])
    DailyUsage(conn).rebuild()
    assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 2
    assert conn.execute("SELECT SUM(quantity) FROM v_daily_usage").fetchone()[0] == pytest.approx(310)


def test_supplies_are_kept_apart(conn, data, tmp_path):
    """Supplies are kept apart."""
    import_bills(
        conn,
        data,
        tmp_path / "in",
        [
            flat_bill(date(2025, 1, 1), date(2025, 1, 31), 10, pod=POD),
            flat_bill(date(2025, 1, 1), date(2025, 1, 31), 20, pod=POD_2),
            gas_bill("01.01.2025", "31.01.2025", smc="62"),
        ],
    )
    yearly = {(r["utility"], r["supply_code"]): r["quantity"] for r in conn.execute("SELECT * FROM v_yearly_usage")}
    assert yearly == {
        ("electricity", POD): pytest.approx(310),
        ("electricity", POD_2): pytest.approx(620),
        ("gas", PDR): pytest.approx(62),
    }
    assert {r["supply_code"] for r in weekly(conn)} == {POD, POD_2, PDR}


def test_adjustments_count_in_yearly_cost_only(conn, data, tmp_path):
    """Adjustments count in yearly cost only."""
    adjustment = (
        "Bolletta energia elettrica\nPeriodo: dal 01.01.2024 al 31.03.2025\n"
        f"POD (Punto di prelievo): {POD}\nAltre partite\nTotale bolletta/contratto 16,25 €\n"
    )
    import_bills(conn, data, tmp_path / "in", [flat_bill(s, e) for s, e in YEAR_2025] + [adjustment])
    year = conn.execute("SELECT * FROM v_yearly_usage").fetchone()
    assert (year["quantity"], year["cost_eur"]) == (pytest.approx(3650), pytest.approx(730))
    assert (year["adjustments_eur"], year["total_cost_eur"]) == (pytest.approx(16.25), pytest.approx(746.25))
    assert sum(w["cost_eur"] for w in weekly(conn)) == pytest.approx(730)


def test_adjustment_from_two_files_counts_once(conn, data, tmp_path):
    """Count once the euros of a bill with adjustment lines imported twice, like its usage.

    E.g. a file and the portal's copy of the same bill.
    """
    adjustment = (
        "Bolletta energia elettrica\nPeriodo: dal 01.01.2024 al 31.03.2025\n"
        f"POD (Punto di prelievo): {POD}\nAltre partite\nTotale bolletta/contratto 16,25 €\n"
    )
    import_bills(conn, data, tmp_path / "in", [flat_bill(s, e) for s, e in YEAR_2025] + [adjustment])
    make_pdf(tmp_path / "again" / "copy.pdf", ["Copia conforme\n", adjustment])  # other bytes, same bill
    Importer(conn, data).import_paths([tmp_path / "again"])
    DailyUsage(conn).rebuild()
    assert conn.execute("SELECT COUNT(*) FROM v_duplicate_periods").fetchone()[0] == 1
    year = conn.execute("SELECT * FROM v_yearly_usage").fetchone()
    assert (year["adjustments_eur"], year["total_cost_eur"]) == (pytest.approx(16.25), pytest.approx(746.25))


def test_gap_leaves_weeks_out(conn, data, tmp_path):
    """Gap leaves weeks out."""
    import_bills(
        conn,
        data,
        tmp_path / "in",
        [flat_bill(date(2025, 1, 1), date(2025, 1, 31)), flat_bill(date(2025, 3, 1), date(2025, 3, 31))],
    )
    weeks = [w["week"] for w in weekly(conn)]
    assert 7 not in weeks  # 12-18 February
    assert sum(w["days_covered"] for w in weekly(conn)) == 62


def test_missing_cost_leaves_weekly_cost_empty_but_keeps_kwh(conn, data, tmp_path):
    """Missing cost leaves weekly cost empty but keeps kWh."""
    bill = flat_bill(date(2025, 1, 1), date(2025, 1, 31)).replace("Totale bolletta/contratto", "Altro")
    import_bills(conn, data, tmp_path / "in", [bill])
    weeks = weekly(conn)
    assert sum(w["quantity"] for w in weeks) == pytest.approx(310)
    assert all(w["cost_eur"] is None for w in weeks)
    assert all(w["materia_eur"] is not None for w in weeks)
