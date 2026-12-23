"""Spread each billed period over its days (table daily_usage), and fill the days no bill covers.

Weekly and yearly totals are SQL views over daily_usage (see the migrations). The days no
bill covers are filled from the portal's usage history and meter readings (see readings.py).
"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta

from hera_analyzer.models import UsageSource
from hera_analyzer.readings import GapFiller

# cost line that feeds daily_usage.materia_eur, per utility
MATERIA_LINE = {"electricity": "materia_energia_eur", "gas": "materia_gas_eur"}


class DailyUsage:
    """Owns the daily_usage table: each billed period spread evenly over its days.

    Overlapping periods of a supply are all kept and add up: a bill's amounts are net of
    what the previous bill estimated for the same days, so only their sum is right.
    Adjustments (no quantity), duplicates of a bill already imported and cancelled bills are
    left out. The days no bill covers are then filled from the portal where it can (GapFiller).
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        """Work on this database.

        Args:
            conn: The database connection.
        """
        self.conn = conn

    def rebuild(self) -> int:
        """Recompute daily_usage from the current periods and the portal's data.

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

        rows: list[tuple[int | None, str, int, str, float, str, float | None, float | None, str]] = []
        covered: dict[int, set[str]] = {}
        units: dict[int, str] = {}
        for p in periods:
            units.setdefault(p["supply_id"], p["unit"])
            billed = covered.setdefault(p["supply_id"], set())
            n = p["days"]
            quantity = p["quantity"] / n
            cost = p["total_eur"] / n if p["total_eur"] is not None else None
            materia = p["materia_eur"] / n if p["materia_eur"] is not None else None
            start = date.fromisoformat(p["period_start"])
            for offset in range(n):
                day = (start + timedelta(days=offset)).isoformat()
                billed.add(day)
                rows.append(
                    (
                        p["period_id"],
                        day,
                        p["supply_id"],
                        p["utility"],
                        quantity,
                        p["unit"],
                        cost,
                        materia,
                        UsageSource.BILL,
                    )
                )
        rows.extend(GapFiller(conn).rows(covered, units))

        with conn:
            conn.execute("DELETE FROM daily_usage")
            conn.executemany(
                "INSERT INTO daily_usage (period_id, day, supply_id, utility, quantity, unit, cost_eur, materia_eur,"
                " source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
        return len(rows)
