"""What the web pages show, read from the database's views."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from hera_analyzer.jobs import SyncRunStore
from hera_analyzer.models import Severity
from hera_analyzer.report import PAGE, UTILITY_TITLE, ReportWriter, tab_key


@dataclass(frozen=True, slots=True)
class ReportLink:
    """A supply's tab of the report page.

    Attributes:
        label: The supply's utility and name, for people.
        href: The page's address with the tab selected, e.g. /reports/index.html#gas-3.
    """

    label: str
    href: str


class Dashboard:
    """Reads what the web pages show; it never writes."""

    def __init__(self, conn: sqlite3.Connection, report_dir: Path) -> None:
        """Read from this database and report folder.

        Args:
            conn: The database connection.
            report_dir: Where the sync job writes the HTML reports.
        """
        self.conn = conn
        self.report_dir = report_dir

    def supplies(self) -> list[sqlite3.Row]:
        """Return the supplies with billed periods, as `hera supplies` lists them."""
        return self.conn.execute("SELECT * FROM v_supplies WHERE periods > 0 ORDER BY utility, name").fetchall()

    def periods(self, utility: str | None = None, supply: str | None = None) -> list[sqlite3.Row]:
        """Return the billed periods, as `hera list` lists them.

        Args:
            utility: Only this utility's.
            supply: Only this supply's (code or label).

        Returns:
            Rows of v_periods, with a `cancelled` flag.
        """
        return self.conn.execute(
            "SELECT p.*, c.period_id IS NOT NULL AS cancelled FROM v_periods p"
            " LEFT JOIN v_cancelled_periods c ON c.period_id = p.period_id"
            " WHERE (? IS NULL OR utility = ?) AND (? IS NULL OR supply_code = ? OR supply_name = ?)"
            " ORDER BY utility, supply_name, period_start DESC",
            (utility, utility, supply, supply, supply),
        ).fetchall()

    def findings(self) -> list[sqlite3.Row]:
        """Return the findings of the last check run, most serious first."""
        order = " ".join(f"WHEN '{s}' THEN {s.rank}" for s in Severity)
        return self.conn.execute(
            f"SELECT * FROM check_results ORDER BY CASE severity {order} END, check_name, id"
        ).fetchall()

    def finding_counts(self) -> dict[str, int]:
        """Return the number of findings per severity."""
        counts = {str(s): 0 for s in Severity}
        for severity, n in self.conn.execute("SELECT severity, COUNT(*) FROM check_results GROUP BY severity"):
            counts[severity] = n
        return counts

    def sync_runs(self, limit: int = 20) -> list[sqlite3.Row]:
        """Return the latest sync runs, newest first."""
        return SyncRunStore(self.conn).recent(limit)

    def reports(self) -> list[ReportLink]:
        """Return a link to each supply's tab of the report page; none before the page is written."""
        if not (self.report_dir / PAGE).is_file():
            return []
        return [
            ReportLink(f"{UTILITY_TITLE[s['utility']]} {s['name']}", f"/reports/{PAGE}#{tab_key(s)}")
            for s in ReportWriter(self.conn).supplies()
        ]
