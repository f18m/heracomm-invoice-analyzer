"""Spread each billed period over its days (table daily_usage).

Weekly and yearly totals are SQL views over daily_usage (see the migrations).
"""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta

# cost line that feeds daily_usage.materia_eur, per utility
MATERIA_LINE = {"electricity": "materia_energia_eur"}


def rebuild_daily_usage(conn: sqlite3.Connection) -> int:
    """Recompute daily_usage from the current periods. Returns the number of days written.

    Each period's quantity and costs are divided evenly over its days. Where periods
    overlap (e.g. a re-billing), the newer one wins: later issue_date, else later
    period_end, then later period_start, then the later-imported document.
    """
    materia_names = sorted(set(MATERIA_LINE.values()))
    periods = conn.execute(
        f"""
        SELECT p.period_id, p.utility, p.period_start, p.days, p.quantity, p.unit, p.total_eur,
               (SELECT v.value FROM period_values v
                 WHERE v.period_id = p.period_id
                   AND v.name IN ({", ".join("?" * len(materia_names))})) AS materia_eur
        FROM v_periods p
        WHERE p.quantity IS NOT NULL
        ORDER BY COALESCE(p.issue_date, p.period_end), p.period_start, p.document_id, p.seq
        """,
        materia_names,
    ).fetchall()

    days: dict[tuple[str, str], tuple] = {}
    for p in periods:  # oldest first, so newer periods overwrite older ones
        n = p["days"]
        per_day = (
            p["quantity"] / n,
            p["total_eur"] / n if p["total_eur"] is not None else None,
            p["materia_eur"] / n if p["materia_eur"] is not None else None,
        )
        start = date.fromisoformat(p["period_start"])
        for offset in range(n):
            day = (start + timedelta(days=offset)).isoformat()
            days[(p["utility"], day)] = (p["period_id"], per_day[0], p["unit"], per_day[1], per_day[2])

    with conn:
        conn.execute("DELETE FROM daily_usage")
        conn.executemany(
            "INSERT INTO daily_usage (utility, day, period_id, quantity, unit, cost_eur, materia_eur)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(utility, day, *values) for (utility, day), values in sorted(days.items())],
        )
    return len(days)
