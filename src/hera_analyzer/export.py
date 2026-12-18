"""CSV export of the views, for spreadsheets."""
from __future__ import annotations

import csv
import sqlite3
import sys
from pathlib import Path
from typing import TextIO

# what `hera export csv WHAT` can write, and the query behind it
EXPORTS = {
    "supplies": "SELECT * FROM v_supplies ORDER BY utility, name",
    "periods": "SELECT * FROM v_periods ORDER BY utility, supply_name, period_start",
    "electricity-periods": "SELECT * FROM v_electricity_periods ORDER BY supply_name, period_start",
    "gas-periods": "SELECT * FROM v_gas_periods ORDER BY supply_name, period_start",
    "daily": "SELECT * FROM v_daily_usage ORDER BY utility, supply_name, day",
    "weekly": "SELECT * FROM v_weekly_usage ORDER BY utility, supply_name, year, week",
    "yearly": "SELECT * FROM v_yearly_usage ORDER BY utility, supply_name, year",
    "checks": "SELECT * FROM check_results ORDER BY severity, check_name, id",
}


def export_csv(conn: sqlite3.Connection, what: str, out: Path | None) -> int:
    """Write one view as CSV to a file, or to standard output if out is None.
    Returns the number of rows."""
    if out is None:
        return _write(conn, what, sys.stdout)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as f:
        return _write(conn, what, f)


def _write(conn: sqlite3.Connection, what: str, f: TextIO) -> int:
    cursor = conn.execute(EXPORTS[what])
    writer = csv.writer(f)
    writer.writerow(col[0] for col in cursor.description)
    rows = 0
    for row in cursor:
        writer.writerow(row)
        rows += 1
    return rows
