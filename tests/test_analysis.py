from datetime import date

import pytest
from conftest import flat_bill, import_bills

from hera_analyzer.analysis import rebuild_daily_usage

YEAR_2025 = [  # six back-to-back bimonthly bills
    (date(2025, 1, 1), date(2025, 2, 28)), (date(2025, 3, 1), date(2025, 4, 30)),
    (date(2025, 5, 1), date(2025, 6, 30)), (date(2025, 7, 1), date(2025, 8, 31)),
    (date(2025, 9, 1), date(2025, 10, 31)), (date(2025, 11, 1), date(2025, 12, 31)),
]


def weekly(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM v_weekly_usage ORDER BY year, week")]


def test_fully_billed_year_counts_every_day(conn, data, tmp_path):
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
    import_bills(conn, data, tmp_path / "in", [flat_bill(date(2024, 1, 1), date(2024, 6, 30)),
                                               flat_bill(date(2024, 7, 1), date(2024, 12, 31))])
    year = conn.execute("SELECT * FROM v_yearly_usage").fetchone()
    assert year["days_covered"] == 366
    assert year["quantity"] == pytest.approx(3660)


def test_week_split_between_two_bills_sums_both(conn, data, tmp_path):
    import_bills(conn, data, tmp_path / "in", [flat_bill(date(2025, 1, 1), date(2025, 1, 10), 10),
                                               flat_bill(date(2025, 1, 11), date(2025, 1, 31), 20)])
    week2 = weekly(conn)[1]
    assert (week2["week"], week2["week_start"], week2["week_end"]) == (2, "2025-01-08", "2025-01-14")
    assert (week2["days_covered"], week2["periods"]) == (7, 2)
    assert week2["quantity"] == pytest.approx(3 * 10 + 4 * 20)


def test_last_week_absorbs_31_december(conn, data, tmp_path):
    import_bills(conn, data, tmp_path / "in", [flat_bill(s, e) for s, e in YEAR_2025])
    last = weekly(conn)[-1]
    assert (last["week"], last["week_start"], last["week_end"], last["days_covered"]) == (52, "2025-12-24", "2025-12-31", 8)
    assert last["quantity_per_day"] == pytest.approx(10)


def test_bill_across_new_year_is_split_between_years(conn, data, tmp_path):
    import_bills(conn, data, tmp_path / "in", [flat_bill(date(2024, 12, 1), date(2025, 1, 31))])
    per_year = dict(conn.execute("SELECT year, days_covered FROM v_yearly_usage").fetchall())
    assert per_year == {2024: 31, 2025: 31}


def test_newer_bill_wins_on_overlap_by_period_end(conn, data, tmp_path):
    import_bills(conn, data, tmp_path / "in", [flat_bill(date(2025, 2, 1), date(2025, 3, 31), 10),
                                               flat_bill(date(2025, 2, 1), date(2025, 4, 30), 30)])
    total = conn.execute("SELECT SUM(quantity), COUNT(*) FROM daily_usage").fetchone()
    assert tuple(total) == (pytest.approx(89 * 30), 89)


def test_newer_bill_wins_on_overlap_by_issue_date(conn, data, tmp_path):
    import_bills(conn, data, tmp_path / "in", [flat_bill(date(2025, 2, 1), date(2025, 4, 30), 10),
                                               flat_bill(date(2025, 2, 1), date(2025, 3, 31), 30)])
    # issue dates are not parsed yet; set them as a future parser would
    conn.execute("UPDATE billing_periods SET issue_date = '2025-05-10' WHERE period_end = '2025-04-30'")
    conn.execute("UPDATE billing_periods SET issue_date = '2025-06-20' WHERE period_end = '2025-03-31'")
    rebuild_daily_usage(conn)
    total = conn.execute("SELECT SUM(quantity) FROM daily_usage").fetchone()[0]
    assert total == pytest.approx(59 * 30 + 30 * 10)


def test_gap_leaves_weeks_out(conn, data, tmp_path):
    import_bills(conn, data, tmp_path / "in", [flat_bill(date(2025, 1, 1), date(2025, 1, 31)),
                                               flat_bill(date(2025, 3, 1), date(2025, 3, 31))])
    weeks = [w["week"] for w in weekly(conn)]
    assert 7 not in weeks  # 12-18 February
    assert sum(w["days_covered"] for w in weekly(conn)) == 62


def test_missing_cost_leaves_weekly_cost_empty_but_keeps_kwh(conn, data, tmp_path):
    bill = flat_bill(date(2025, 1, 1), date(2025, 1, 31)).replace("Totale bolletta/contratto", "Altro")
    import_bills(conn, data, tmp_path / "in", [bill])
    weeks = weekly(conn)
    assert sum(w["quantity"] for w in weeks) == pytest.approx(310)
    assert all(w["cost_eur"] is None for w in weeks)
    assert all(w["materia_eur"] is not None for w in weeks)
