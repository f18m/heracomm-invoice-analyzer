"""Spread each billed period over its days (table daily_usage).

Weekly and yearly totals are SQL views over daily_usage (see the migrations).
"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta

# cost line that feeds daily_usage.materia_eur, per utility
MATERIA_LINE = {"electricity": "materia_energia_eur", "gas": "materia_gas_eur"}


class DailyUsage:
    """Owns the daily_usage table: each billed period spread evenly over its days.

    Overlapping periods of a supply are all kept and add up: a bill's amounts are net of
    what the previous bill estimated for the same days, so only their sum is right.
    Adjustments (no quantity), duplicates of a bill already imported and cancelled bills are
    left out.
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        """Work on this database.

        Args:
            conn: The database connection.
        """
        self.conn = conn

    def rebuild(self) -> int:
        """Recompute daily_usage from the current periods.

        Returns:
            The number of rows written.
        """
        conn = self.conn
        materia_names = sorted(set(MATERIA_LINE.values()))
        periods = conn.execute(
            f"""
            SELECT p.period_id, p.supply_id, p.utility, p.period_start, p.days, p.quantity, p.unit, p.total_eur,
                   (SELECT v.value FROM period_values v
                     WHERE v.period_id = p.period_id
                       AND v.name IN ({", ".join("?" * len(materia_names))})) AS materia_eur
            FROM v_periods p
            WHERE p.kind = 'usage' AND p.quantity IS NOT NULL
              AND p.period_id NOT IN (SELECT period_id FROM v_duplicate_periods)
              AND p.period_id NOT IN (SELECT period_id FROM v_cancelled_periods)
            ORDER BY p.period_id
            """,
            materia_names,
        ).fetchall()

        rows = []
        for p in periods:
            n = p["days"]
            quantity = p["quantity"] / n
            cost = p["total_eur"] / n if p["total_eur"] is not None else None
            materia = p["materia_eur"] / n if p["materia_eur"] is not None else None
            start = date.fromisoformat(p["period_start"])
            for offset in range(n):
                day = (start + timedelta(days=offset)).isoformat()
                rows.append((p["period_id"], day, p["supply_id"], p["utility"], quantity, p["unit"], cost, materia))

        with conn:
            conn.execute("DELETE FROM daily_usage")
            conn.executemany(
                "INSERT INTO daily_usage (period_id, day, supply_id, utility, quantity, unit, cost_eur, materia_eur)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
        return len(rows)
