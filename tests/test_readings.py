"""Meter readings and usage history from the portal: storing them, and the days they fill. All data is made up."""

from datetime import date

import pytest

from conftest import POD, flat_bill, import_bills
from hera_analyzer.analysis import DailyUsage
from hera_analyzer.checks import Checker
from hera_analyzer.models import ReadingKind
from hera_analyzer.portal import ContractReadings, MeterReading, UsageEntry
from hera_analyzer.readings import ReadingStore
from hera_analyzer.report import SupplyReportBuilder

ACTUAL, ESTIMATED = ReadingKind.ACTUAL, ReadingKind.ESTIMATED


def reading(day, value, kind=ACTUAL, meter="M-1", source="archive", bands=()):
    """Return a made-up meter reading."""
    return MeterReading(meter, day, kind, value, bands, source)


@pytest.fixture
def gap(conn, data, tmp_path):
    """Import two electricity bills of 10 kWh and 2 EUR a day with no bill for March and April 2025.

    Returns:
        The supply's id.
    """
    import_bills(
        conn,
        data,
        tmp_path / "in",
        [flat_bill(date(2025, 1, 1), date(2025, 2, 28)), flat_bill(date(2025, 5, 1), date(2025, 6, 30))],
    )
    return conn.execute("SELECT id FROM supplies WHERE code = ?", (POD,)).fetchone()[0]


def filled(conn):
    """Return the days filled from the portal: day -> (source, quantity)."""
    rows = conn.execute("SELECT day, source, quantity FROM daily_usage WHERE source <> 'bill' ORDER BY day")
    return {r["day"]: (r["source"], round(r["quantity"], 6)) for r in rows}


def test_gap_is_filled_from_usage_history_then_readings(conn, gap):
    """Fill the days no bill covers: usage history first, then actual readings; billed days stay as they are."""
    ReadingStore(conn).save(
        gap,
        ContractReadings(
            readings=[
                reading(date(2025, 3, 15), 1000, bands=(("F1", 600), ("F2", 400))),
                reading(date(2025, 4, 10), 1260),
                reading(date(2025, 4, 20), 9999, ESTIMATED),  # estimated: not used
                reading(date(2025, 4, 30), 1560),
                # turbobilling readings of the same supply are not added to the archive's
                reading(date(2025, 3, 1), 0, source="turbobilling", meter="T"),
                reading(date(2025, 4, 30), 5000, source="turbobilling", meter="T"),
            ],
            usage=[
                UsageEntry("D-1", date(2025, 3, 1), date(2025, 3, 31), 310, ACTUAL),
                UsageEntry("D-2", date(2025, 4, 1), date(2025, 4, 30), 9000, ESTIMATED),  # estimated: not used
                UsageEntry("D-0", date(2025, 2, 1), date(2025, 2, 28), 5000, ACTUAL),  # billed days: not used
            ],
        ),
    )
    DailyUsage(conn).rebuild()

    days = filled(conn)
    assert len(days) == 61  # 1 March .. 30 April
    assert days["2025-03-01"] == days["2025-03-31"] == ("usage_history", 10)
    assert days["2025-04-01"] == days["2025-04-10"] == ("meter_readings", 10)  # 260 kWh over 26 days
    assert days["2025-04-11"] == days["2025-04-30"] == ("meter_readings", 15)  # 300 kWh over 20 days
    billed = conn.execute("SELECT SUM(quantity), COUNT(*) FROM daily_usage WHERE source = 'bill'").fetchone()
    assert tuple(billed) == (pytest.approx(1200), 120)

    year = conn.execute("SELECT * FROM v_yearly_usage").fetchone()
    assert year["quantity"] == pytest.approx(1200 + 310 + 100 + 300)
    assert (year["days_covered"], year["days_filled"]) == (181, 61)
    assert year["quantity_filled"] == pytest.approx(710)
    assert year["cost_eur"] == pytest.approx(240)  # the billed days' cost; filled days have none
    week = conn.execute("SELECT * FROM v_weekly_usage WHERE week = 12").fetchone()  # 18-24 March: all filled
    assert (week["days_filled"], week["quantity_filled"], week["cost_eur"], week["periods"]) == (7, 70, None, 0)
    march = conn.execute("SELECT filled_from, periods, cost_eur FROM v_daily_usage WHERE day = '2025-03-02'").fetchone()
    assert tuple(march) == ("usage_history", 0, None)
    bands = conn.execute("SELECT band, value FROM meter_reading_bands ORDER BY band").fetchall()
    assert [tuple(b) for b in bands] == [("F1", 600), ("F2", 400)]


def test_readings_that_cannot_be_trusted_fill_nothing(conn, gap):
    """Skip pairs further apart than 100 days, a register that went down, and two different meters."""
    ReadingStore(conn).save(
        gap,
        ContractReadings(
            readings=[
                reading(date(2024, 11, 1), 100),
                reading(date(2025, 3, 10), 1000),  # 129 days after the previous one
                reading(date(2025, 3, 20), 50),  # lower: a new meter, or one that wrapped around
                reading(date(2025, 4, 1), 500, meter="M-2"),  # another meter: not diffed with M-1
                reading(date(2025, 4, 5), 540, meter="M-2"),
            ],
            usage=[],
        ),
    )
    DailyUsage(conn).rebuild()
    assert filled(conn) == {f"2025-04-0{d}": ("meter_readings", 10) for d in (2, 3, 4, 5)}


def test_readings_only_turbobilling_are_used_without_an_archive(conn, gap):
    """Use the turbobilling readings when the archive has no actual reading of the supply."""
    ReadingStore(conn).save(
        gap,
        ContractReadings(
            readings=[
                reading(date(2025, 3, 1), 0, source="turbobilling"),
                reading(date(2025, 3, 3), 8, source="turbobilling"),
                reading(date(2025, 3, 2), 999, ESTIMATED),
            ],
            usage=[],
        ),
    )
    DailyUsage(conn).rebuild()
    assert filled(conn) == {"2025-03-02": ("meter_readings", 4), "2025-03-03": ("meter_readings", 4)}


def test_saving_again_updates_and_counts_only_new_ones(conn, gap):
    """Store a reading or entry once; a second listing updates it (an estimate turned actual) and is not new."""
    store = ReadingStore(conn)
    first = ContractReadings(
        [reading(date(2025, 3, 1), 10, ESTIMATED)], [UsageEntry("", date(2025, 3, 1), date(2025, 3, 2), 4, ACTUAL)]
    )
    saved = store.save(gap, first)
    assert (saved.readings, saved.new_readings, saved.usage, saved.new_usage) == (1, 1, 1, 1)
    again = ContractReadings([reading(date(2025, 3, 1), 11), reading(date(2025, 3, 2), 13)], first.usage)
    saved = store.save(gap, again)
    assert (saved.readings, saved.new_readings, saved.usage, saved.new_usage) == (2, 1, 1, 0)
    rows = conn.execute("SELECT read_on, kind, value FROM meter_readings ORDER BY read_on").fetchall()
    assert [tuple(r) for r in rows] == [("2025-03-01", "actual", 11), ("2025-03-02", "actual", 13)]
    assert conn.execute("SELECT COUNT(*) FROM portal_usage").fetchone()[0] == 1


def test_gap_check_says_how_much_the_portal_filled(conn, gap):
    """The gap check names the gap and how many of its days the portal filled."""
    ReadingStore(conn).save(gap, ContractReadings([reading(date(2025, 4, 20), 0), reading(date(2025, 4, 30), 50)], []))
    DailyUsage(conn).rebuild()
    gaps = [f.message for f in Checker(conn).run() if f.check_name == "period_gap"]
    assert gaps == [
        f"electricity {POD}: no bill covers 2025-03-01..2025-04-30 (10 of its 61 days filled from the portal)"
    ]


def test_report_weeks_say_what_the_portal_filled(conn, gap):
    """The report's weeks carry the usage filled from the portal, and the year its days."""
    ReadingStore(conn).save(
        gap, ContractReadings([], [UsageEntry("D", date(2025, 3, 1), date(2025, 3, 31), 310, ACTUAL)])
    )
    DailyUsage(conn).rebuild()
    weeks = SupplyReportBuilder(conn).weeks(gap)[2025]
    assert weeks.days_filled == 31
    assert weeks.filled[11] == pytest.approx(70)  # week 12: 18-24 March
    assert weeks.filled[0] is None
    assert weeks.days_billed == 120 + 31
    # the year's cost and average price are those of the billed days, even with a week half billed, half filled
    assert (weeks.cost_total, weeks.cost_weeks_quantity) == (pytest.approx(240), pytest.approx(1200))
