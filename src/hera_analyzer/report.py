"""The HTML pages (weekly per year, and yearly totals) rendered from the database, one pair per supply."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from jinja2 import Environment, PackageLoader

from hera_analyzer import PROJECT_URL, __version__

WEEKLY_PAGE = "consumi_settimanali.html"
YEARLY_PAGE = "consumi_annuali.html"
# yearly chart shows only years with at least this share of days billed
MIN_YEARLY_COVERAGE_PCT = 90
UTILITY_TITLE = {"electricity": "Energia elettrica", "gas": "Gas", "water": "Acqua"}


def round_eur(value: float | None) -> float | None:
    """Round an amount to the cent, keeping None."""
    return round(value, 2) if value is not None else None


class ReportWriter:
    """Writes the weekly and yearly HTML pages of each supply."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        env: Environment | None = None,
        now: Callable[[], datetime] = datetime.now,
    ) -> None:
        """Read from this database.

        Args:
            conn: The database connection (daily_usage must be up to date).
            env: The Jinja2 environment (default: the package's templates).
            now: The clock, for the time printed in each page's footer; tests pass a fake.
        """
        self.conn = conn
        self.env = env or Environment(loader=PackageLoader("hera_analyzer", "templates"), autoescape=False)
        self.now = now

    def weekly_data(self, supply_id: int) -> dict[str, dict[str, list[Any]]]:
        """Return, per year, the weeks with data, in the shape the weekly template expects."""
        data: dict[str, dict[str, list[Any]]] = {}
        for w in self.conn.execute(
            "SELECT * FROM v_weekly_usage WHERE supply_id = ? ORDER BY year, week", (supply_id,)
        ):
            year = data.setdefault(
                str(w["year"]),
                {
                    "settimane": [],
                    "date": [],
                    "consumo_giornaliero": [],
                    "consumo_settimanale": [],
                    "costo_materia_settimana_eur": [],
                    "costo_totale_settimana_eur": [],
                    "giorni_coperti": [],
                },
            )
            year["settimane"].append(w["week"])
            year["date"].append(w["week_start"])
            year["consumo_giornaliero"].append(round(w["quantity_per_day"], 2))
            year["consumo_settimanale"].append(round(w["quantity"], 2))
            year["costo_materia_settimana_eur"].append(round_eur(w["materia_eur"]))
            year["costo_totale_settimana_eur"].append(round_eur(w["cost_eur"]))
            year["giorni_coperti"].append(w["days_covered"])
        return data

    def yearly_data(self, supply_id: int) -> dict[str, list[Any]]:
        """Return the yearly totals, in the shape the yearly template expects.

        Only years with more than MIN_YEARLY_COVERAGE_PCT of their days billed are shown.
        """
        rows = self.conn.execute(
            "SELECT * FROM v_yearly_usage WHERE supply_id = ? AND coverage_pct > ? ORDER BY year",
            (supply_id, MIN_YEARLY_COVERAGE_PCT),
        ).fetchall()
        return {
            "anni": [r["year"] for r in rows],
            "costi_totali_eur": [round_eur(r["total_cost_eur"]) for r in rows],
            "consumi_totali": [round(r["quantity"], 2) for r in rows],
            "copertura_percento": [round(r["coverage_pct"], 1) for r in rows],
        }

    def supplies(self, utility: str | None = None, supply: str | None = None) -> list[sqlite3.Row]:
        """Return the supplies with billed consumption.

        Args:
            utility: Only this utility's supplies.
            supply: Only this supply (code or label).

        Returns:
            Rows of v_supplies.
        """
        return self.conn.execute(
            "SELECT s.* FROM v_supplies s"
            " WHERE EXISTS (SELECT 1 FROM daily_usage u WHERE u.supply_id = s.supply_id)"
            "   AND (? IS NULL OR s.utility = ?) AND (? IS NULL OR s.code = ? OR s.label = ?)"
            " ORDER BY s.utility, s.name",
            (utility, utility, supply, supply, supply),
        ).fetchall()

    @staticmethod
    def folder_name(supply: sqlite3.Row) -> str:
        """Return the folder name for a supply's pages, e.g. electricity_IT001E12345678."""
        return f"{supply['utility']}_{re.sub(r'[^A-Za-z0-9_-]+', '-', supply['name']).strip('-')}"

    def write(self, out_dir: Path, utility: str | None = None, supply: str | None = None) -> list[Path]:
        """Write the two pages of each supply into its own folder.

        Args:
            out_dir: The report folder; one subfolder per supply.
            utility: Only this utility's supplies.
            supply: Only this supply (code or label).

        Returns:
            The pages written.
        """
        written = []
        # every page says which hera wrote it and when (local time), with a link to the project
        footer = {
            "version": __version__,
            "generated_at": self.now().astimezone().strftime("%Y-%m-%d %H:%M %Z").strip(),
            "project_url": PROJECT_URL,
        }
        for s in self.supplies(utility, supply):
            folder = out_dir / self.folder_name(s)
            folder.mkdir(parents=True, exist_ok=True)
            unit = self.conn.execute(
                "SELECT unit FROM daily_usage WHERE supply_id = ? LIMIT 1", (s["supply_id"],)
            ).fetchone()[0]
            # the title lands in HTML and JavaScript strings: keep a label from breaking out of them
            title = re.sub(r"[<>&`'\"\\$]", "", f"{UTILITY_TITLE[s['utility']]} - {s['name']}")
            common = {"titolo": title, "unit": unit, **footer}
            pages = [
                (
                    folder / WEEKLY_PAGE,
                    "html_template.j2",
                    {**common, "dati_json": json.dumps(self.weekly_data(s["supply_id"]), indent=2)},
                ),
                (
                    folder / YEARLY_PAGE,
                    "html_yearly_template.j2",
                    {**common, "yearly_json": json.dumps(self.yearly_data(s["supply_id"]), indent=2)},
                ),
            ]
            for path, template, context in pages:
                path.write_text(self.env.get_template(template).render(context), encoding="utf-8")
                written.append(path)
        return written
