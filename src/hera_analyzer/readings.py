"""Meter readings and usage history from Hera's portal: storing them, and the days they fill.

`hera portal sync` stores what the portal lists for each supply (ReadingStore). When the
daily usage is rebuilt, GapFiller fills the days no bill covers, never changing a billed day:

1. with the portal's usage history, whose entries are the billed periods as the portal
   summarises them (a bill whose PDF is missing from the archive, e.g. one the portal no
   longer hands out), spread evenly over their days;
2. else with the meter readings: the difference between two consecutive actual readings
   of the same meter, spread evenly over the days between them.

Only actual readings and usage entries count: estimated ones are stored but not used.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import pairwise

from hera_analyzer.importer import utc_now
from hera_analyzer.models import UTILITY_UNIT, ReadingKind, UsageSource, Utility
from hera_analyzer.portal import ContractReadings

# a row of daily_usage for a day filled from the portal: period_id (None), day, supply_id,
# utility, quantity, unit, cost_eur and materia_eur (None), source
FilledRow = tuple[None, str, int, str, float, str, None, None, str]

# Two readings further apart than this are not used: consumption spread evenly over a longer
# stretch would hide the seasons (gas in winter) too much.
MAX_READING_GAP_DAYS = 100


@dataclass(frozen=True, slots=True)
class Saved:
    """What ReadingStore.save wrote for one contract.

    Attributes:
        readings: Meter readings listed by the portal.
        new_readings: Those not stored before.
        usage: Usage history entries listed.
        new_usage: Those not stored before.
    """

    readings: int
    new_readings: int
    usage: int
    new_usage: int


class ReadingStore:
    """Owns the meter_readings, meter_reading_bands and portal_usage tables."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        """Work on this database.

        Args:
            conn: The database connection.
        """
        self.conn = conn

    def supplies(self) -> list[tuple[int, str, str]]:
        """Return the supplies with a code: id, utility and code (POD, PDR or water contract)."""
        rows = self.conn.execute("SELECT id, utility, code FROM supplies WHERE code IS NOT NULL ORDER BY id")
        return [(r[0], r[1], r[2]) for r in rows]

    def save(self, supply_id: int, data: ContractReadings) -> Saved:
        """Store a contract's readings and usage history under a supply.

        A reading or entry seen before is updated (the portal can turn an estimate into an
        actual reading) and keeps its first_seen.

        Args:
            supply_id: The supply the contract's readings belong to.
            data: What the portal listed.

        Returns:
            How many were listed and how many were new.
        """
        now = utc_now()
        new_readings = new_usage = 0
        with self.conn:
            for r in data.readings:
                row = self.conn.execute(
                    "SELECT id FROM meter_readings WHERE supply_id = ? AND source = ? AND meter_id = ? AND read_on = ?",
                    (supply_id, r.source, r.meter_id, r.read_on.isoformat()),
                ).fetchone()
                if row:
                    reading_id = row[0]
                    self.conn.execute(
                        "UPDATE meter_readings SET kind = ?, value = ?, last_seen = ? WHERE id = ?",
                        (r.kind.value, r.value, now, reading_id),
                    )
                    self.conn.execute("DELETE FROM meter_reading_bands WHERE reading_id = ?", (reading_id,))
                else:
                    new_readings += 1
                    cursor = self.conn.execute(
                        "INSERT INTO meter_readings (supply_id, source, meter_id, read_on, kind, value, first_seen,"
                        " last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (supply_id, r.source, r.meter_id, r.read_on.isoformat(), r.kind.value, r.value, now, now),
                    )
                    reading_id = cursor.lastrowid
                bands = {band: value for band, value in r.bands if band}
                self.conn.executemany(
                    "INSERT INTO meter_reading_bands (reading_id, band, value) VALUES (?, ?, ?)",
                    [(reading_id, band, value) for band, value in bands.items()],
                )
            for u in data.usage:
                key = (supply_id, u.document_ref, u.start.isoformat(), u.end.isoformat())
                row = self.conn.execute(
                    "SELECT id FROM portal_usage WHERE supply_id = ? AND document_ref = ? AND period_start = ?"
                    " AND period_end = ?",
                    key,
                ).fetchone()
                if row:
                    self.conn.execute(
                        "UPDATE portal_usage SET quantity = ?, kind = ?, last_seen = ? WHERE id = ?",
                        (u.quantity, u.kind.value, now, row[0]),
                    )
                else:
                    new_usage += 1
                    self.conn.execute(
                        "INSERT INTO portal_usage (supply_id, document_ref, period_start, period_end, quantity, kind,"
                        " first_seen, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (*key, u.quantity, u.kind.value, now, now),
                    )
        return Saved(len(data.readings), new_readings, len(data.usage), new_usage)


class GapFiller:
    """Works out the daily_usage rows of the days no bill covers, from the portal's data."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        """Read from this database.

        Args:
            conn: The database connection.
        """
        self.conn = conn

    def rows(self, covered: dict[int, set[str]], units: dict[int, str]) -> list[FilledRow]:
        """Return the rows filling the supplies' days that no bill covers.

        Args:
            covered: The days (ISO format) covered by a bill, per supply id.
            units: The unit of each supply's bills, per supply id.

        Returns:
            Rows of daily_usage: period_id (None), day, supply_id, utility, quantity, unit,
            cost_eur and materia_eur (None), source.
        """
        rows: list[FilledRow] = []
        for supply_id, utility in self.conn.execute(
            "SELECT id, utility FROM supplies WHERE id IN (SELECT supply_id FROM portal_usage"
            " UNION SELECT supply_id FROM meter_readings) ORDER BY id"
        ).fetchall():
            billed = covered.get(supply_id, set())
            filled: dict[str, tuple[float, UsageSource]] = {}
            for day, quantity in self.from_usage_history(supply_id):
                if day not in billed and day not in filled:
                    filled[day] = (quantity, UsageSource.USAGE_HISTORY)
            for day, quantity in self.from_readings(supply_id):
                if day not in billed and day not in filled:
                    filled[day] = (quantity, UsageSource.METER_READINGS)
            unit = units.get(supply_id) or UTILITY_UNIT[Utility(utility)]
            rows.extend(
                (None, day, supply_id, utility, quantity, unit, None, None, source.value)
                for day, (quantity, source) in sorted(filled.items())
            )
        return rows

    def from_usage_history(self, supply_id: int) -> list[tuple[str, float]]:
        """Return each day of the supply's actual usage entries with its share, oldest entry first."""
        days: list[tuple[str, float]] = []
        for start, end, quantity in self.conn.execute(
            "SELECT period_start, period_end, quantity FROM portal_usage WHERE supply_id = ? AND kind = ?"
            " ORDER BY period_start, id",
            (supply_id, ReadingKind.ACTUAL.value),
        ):
            first, last = date.fromisoformat(start), date.fromisoformat(end)
            n = (last - first).days + 1
            days.extend(((first + timedelta(days=i)).isoformat(), quantity / n) for i in range(n))
        return days

    def from_readings(self, supply_id: int) -> list[tuple[str, float]]:
        """Return the days between consecutive actual readings of a meter, with their share.

        The archive is used when it has actual readings for the supply, else the
        "turbobilling" readings, so the two are not added up. A pair is skipped when the
        register went down (a new meter, or one that wrapped around) or the readings are
        more than MAX_READING_GAP_DAYS apart. A reading is taken as the register at the end
        of its day, so the days after the first reading up to the second one are filled.
        """
        series: dict[tuple[str, str], list[tuple[date, float]]] = defaultdict(list)
        for source, meter, day, value in self.conn.execute(
            "SELECT source, meter_id, read_on, value FROM meter_readings WHERE supply_id = ? AND kind = ?"
            " ORDER BY read_on, id",
            (supply_id, ReadingKind.ACTUAL.value),
        ):
            series[(source, meter)].append((date.fromisoformat(day), value))
        sources = {source for source, _ in series}
        chosen = "archive" if "archive" in sources else "turbobilling"
        days: list[tuple[str, float]] = []
        for (source, _), readings in sorted(series.items()):
            if source != chosen:
                continue
            for (day0, value0), (day1, value1) in pairwise(readings):
                n = (day1 - day0).days
                if n <= 0 or n > MAX_READING_GAP_DAYS or value1 < value0:
                    continue
                share = (value1 - value0) / n
                days.extend(((day0 + timedelta(days=i)).isoformat(), share) for i in range(1, n + 1))
        return days
