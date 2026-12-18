"""The two HTML pages (weekly per year, and yearly totals) rendered from the database."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from jinja2 import Environment, PackageLoader

WEEKLY_PAGE = "consumi_settimanali.html"
YEARLY_PAGE = "consumi_annuali.html"
# yearly chart shows only years with at least this share of days billed
MIN_YEARLY_COVERAGE_PCT = 90


def _env() -> Environment:
    return Environment(loader=PackageLoader("hera_analyzer", "templates"), autoescape=False)


def weekly_data(conn: sqlite3.Connection, utility: str) -> dict:
    """Per year, the weeks with data, in the shape the weekly template expects."""
    data: dict[str, dict] = {}
    for w in conn.execute(
        "SELECT * FROM v_weekly_usage WHERE utility = ? ORDER BY year, week", (utility,)
    ):
        year = data.setdefault(str(w["year"]), {
            "settimane": [], "date": [], "consumo_giornaliero_kwh": [], "consumo_settimanale_kwh": [],
            "costo_materia_energia_settimana_eur": [], "costo_totale_settimana_eur": [], "giorni_coperti": [],
        })
        year["settimane"].append(w["week"])
        year["date"].append(w["week_start"])
        year["consumo_giornaliero_kwh"].append(round(w["quantity_per_day"], 2))
        year["consumo_settimanale_kwh"].append(round(w["quantity"], 2))
        year["costo_materia_energia_settimana_eur"].append(_round(w["materia_eur"]))
        year["costo_totale_settimana_eur"].append(_round(w["cost_eur"]))
        year["giorni_coperti"].append(w["days_covered"])
    return data


def yearly_data(conn: sqlite3.Connection, utility: str) -> dict:
    rows = conn.execute(
        "SELECT * FROM v_yearly_usage WHERE utility = ? AND coverage_pct > ? ORDER BY year",
        (utility, MIN_YEARLY_COVERAGE_PCT),
    ).fetchall()
    return {
        "anni": [r["year"] for r in rows],
        "costi_totali_eur": [_round(r["cost_eur"]) for r in rows],
        "consumi_totali_kwh": [round(r["quantity"], 2) for r in rows],
        "copertura_percento": [round(r["coverage_pct"], 1) for r in rows],
    }


def write_report(conn: sqlite3.Connection, out_dir: Path, utility: str = "electricity") -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    env = _env()
    pages = [
        (out_dir / WEEKLY_PAGE, "html_template.j2", {"dati_json": json.dumps(weekly_data(conn, utility), indent=2)}),
        (out_dir / YEARLY_PAGE, "html_yearly_template.j2",
         {"yearly_json": json.dumps(yearly_data(conn, utility), indent=2)}),
    ]
    for path, template, context in pages:
        path.write_text(env.get_template(template).render(context), encoding="utf-8")
    return [path for path, _, _ in pages]


def _round(value: float | None) -> float | None:
    return round(value, 2) if value is not None else None
