"""The HTML pages (weekly per year, and yearly totals) rendered from the database,
one pair per supply."""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from jinja2 import Environment, PackageLoader

WEEKLY_PAGE = "consumi_settimanali.html"
YEARLY_PAGE = "consumi_annuali.html"
# yearly chart shows only years with at least this share of days billed
MIN_YEARLY_COVERAGE_PCT = 90
UTILITY_TITLE = {"electricity": "Energia elettrica", "gas": "Gas", "water": "Acqua"}


def _env() -> Environment:
    return Environment(loader=PackageLoader("hera_analyzer", "templates"), autoescape=False)


def weekly_data(conn: sqlite3.Connection, supply_id: int) -> dict:
    """Per year, the weeks with data, in the shape the weekly template expects."""
    data: dict[str, dict] = {}
    for w in conn.execute(
        "SELECT * FROM v_weekly_usage WHERE supply_id = ? ORDER BY year, week", (supply_id,)
    ):
        year = data.setdefault(str(w["year"]), {
            "settimane": [], "date": [], "consumo_giornaliero": [], "consumo_settimanale": [],
            "costo_materia_settimana_eur": [], "costo_totale_settimana_eur": [], "giorni_coperti": [],
        })
        year["settimane"].append(w["week"])
        year["date"].append(w["week_start"])
        year["consumo_giornaliero"].append(round(w["quantity_per_day"], 2))
        year["consumo_settimanale"].append(round(w["quantity"], 2))
        year["costo_materia_settimana_eur"].append(_round(w["materia_eur"]))
        year["costo_totale_settimana_eur"].append(_round(w["cost_eur"]))
        year["giorni_coperti"].append(w["days_covered"])
    return data


def yearly_data(conn: sqlite3.Connection, supply_id: int) -> dict:
    rows = conn.execute(
        "SELECT * FROM v_yearly_usage WHERE supply_id = ? AND coverage_pct > ? ORDER BY year",
        (supply_id, MIN_YEARLY_COVERAGE_PCT),
    ).fetchall()
    return {
        "anni": [r["year"] for r in rows],
        "costi_totali_eur": [_round(r["total_cost_eur"]) for r in rows],
        "consumi_totali": [round(r["quantity"], 2) for r in rows],
        "copertura_percento": [round(r["coverage_pct"], 1) for r in rows],
    }


def report_supplies(conn: sqlite3.Connection, utility: str | None = None, supply: str | None = None) -> list:
    """Supplies with billed consumption, optionally only one utility or one supply (code or label)."""
    return conn.execute(
        "SELECT s.* FROM v_supplies s"
        " WHERE EXISTS (SELECT 1 FROM daily_usage u WHERE u.supply_id = s.supply_id)"
        "   AND (? IS NULL OR s.utility = ?) AND (? IS NULL OR s.code = ? OR s.label = ?)"
        " ORDER BY s.utility, s.name",
        (utility, utility, supply, supply, supply),
    ).fetchall()


def supply_folder(supply) -> str:
    """Folder name for a supply's pages, e.g. electricity_IT001E12345678."""
    return f"{supply['utility']}_{re.sub(r'[^A-Za-z0-9_-]+', '-', supply['name']).strip('-')}"


def write_report(conn: sqlite3.Connection, out_dir: Path, utility: str | None = None,
                 supply: str | None = None) -> list[Path]:
    """Write the two pages of each supply into its own folder under out_dir."""
    env = _env()
    written = []
    for s in report_supplies(conn, utility, supply):
        folder = out_dir / supply_folder(s)
        folder.mkdir(parents=True, exist_ok=True)
        unit = conn.execute("SELECT unit FROM daily_usage WHERE supply_id = ? LIMIT 1", (s["supply_id"],)).fetchone()[0]
        # the title lands in HTML and JavaScript strings: keep a label from breaking out of them
        title = re.sub(r"[<>&`'\"\\$]", "", f"{UTILITY_TITLE[s['utility']]} - {s['name']}")
        common = {"titolo": title, "unit": unit}
        pages = [
            (folder / WEEKLY_PAGE, "html_template.j2",
             {**common, "dati_json": json.dumps(weekly_data(conn, s["supply_id"]), indent=2)}),
            (folder / YEARLY_PAGE, "html_yearly_template.j2",
             {**common, "yearly_json": json.dumps(yearly_data(conn, s["supply_id"]), indent=2)}),
        ]
        for path, template, context in pages:
            path.write_text(env.get_template(template).render(context), encoding="utf-8")
            written.append(path)
    return written


def _round(value: float | None) -> float | None:
    return round(value, 2) if value is not None else None
