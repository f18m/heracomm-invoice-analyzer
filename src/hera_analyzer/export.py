"""CSV export of the views, for spreadsheets."""
from __future__ import annotations

import csv
import sqlite3
from pathlib import Path

# what `hera export csv WHAT` can write, and the query behind it
EXPORTS = {
    "periods": "SELECT * FROM v_periods ORDER BY utility, period_start",
    "electricity-periods": "SELECT * FROM v_electricity_periods ORDER BY period_start",
    "daily": "SELECT * FROM daily_usage ORDER BY utility, day",
    "weekly": "SELECT * FROM v_weekly_usage ORDER BY utility, year, week",
    "yearly": "SELECT * FROM v_yearly_usage ORDER BY utility, year",
    "checks": "SELECT * FROM check_results ORDER BY severity, check_name, id",
}


def export_csv(conn: sqlite3.Connection, what: str, out: Path) -> int:
    """Write one view to a CSV file. Returns the number of rows."""
    cursor = conn.execute(EXPORTS[what])
    out.parent.mkdir(parents=True, exist_ok=True)
    rows = 0
    with out.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(col[0] for col in cursor.description)
        for row in cursor:
            writer.writerow(row)
            rows += 1
    return rows
