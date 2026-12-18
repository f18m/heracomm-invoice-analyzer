"""Consistency checks on the current data (`hera check`), stored in check_results.

error:   data is missing or unusable (a PDF that failed to parse)
warning: data is probably wrong or incomplete; look at the bill
info:    worth knowing, usually fine (e.g. an overlap resolved by a re-billing)
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta

# Plausible all-in price range per unit; outside it a value was probably misread.
PRICE_RANGE_EUR = {"kWh": (0.05, 1.50)}
# Tolerance when comparing amounts read from the bill (rounding on the bill itself).
KWH_TOLERANCE = 1.0


@dataclass
class Finding:
    check_name: str
    severity: str
    message: str
    document_id: int | None = None
    period_id: int | None = None


def _run_status(conn) -> list[Finding]:
    findings = []
    for r in conn.execute(
        "SELECT r.document_id, r.parser, r.status, r.message, d.original_name"
        " FROM v_current_runs r JOIN documents d ON d.id = r.document_id"
        " WHERE r.status <> 'ok' ORDER BY d.original_name"
    ):
        severity = {"failed": "error", "partial": "warning", "not_applicable": "info"}[r["status"]]
        findings.append(Finding(f"parse_{r['status']}", severity,
                                f"{r['original_name']} ({r['parser']}): {r['message'] or r['status']}",
                                document_id=r["document_id"]))
    return findings


def _bands(conn) -> list[Finding]:
    findings = []
    for p in conn.execute(
        "SELECT * FROM v_electricity_periods WHERE f1_kwh IS NOT NULL AND f23_kwh IS NOT NULL AND quantity IS NOT NULL"
    ):
        if abs(p["f1_kwh"] + p["f23_kwh"] - p["quantity"]) > KWH_TOLERANCE:
            findings.append(Finding(
                "kwh_bands_sum", "warning",
                f"{p['original_name']} {p['period_start']}..{p['period_end']}: F1 {p['f1_kwh']:g} + F2+F3 "
                f"{p['f23_kwh']:g} kWh differs from the total {p['quantity']:g} kWh",
                p["document_id"], p["period_id"]))
    return findings


def _unit_price(conn) -> list[Finding]:
    findings = []
    for p in conn.execute("SELECT * FROM v_periods WHERE quantity > 0 AND total_eur IS NOT NULL"):
        low_high = PRICE_RANGE_EUR.get(p["unit"])
        if not low_high:
            continue
        price = p["total_eur"] / p["quantity"]
        if not low_high[0] <= price <= low_high[1]:
            findings.append(Finding(
                "unit_price", "warning",
                f"{p['original_name']} {p['period_start']}..{p['period_end']}: {price:.3f} EUR/{p['unit']} "
                f"is outside {low_high[0]}-{low_high[1]} ({p['total_eur']:g} EUR / {p['quantity']:g} {p['unit']})",
                p["document_id"], p["period_id"]))
    return findings


def _coverage(conn) -> list[Finding]:
    """Gaps and overlaps between consecutive periods of the same utility."""
    findings = []
    rows = conn.execute(
        "SELECT * FROM v_periods ORDER BY utility, period_start, period_end"
    ).fetchall()
    previous = None
    covered_until: date | None = None
    for p in rows:
        start, end = date.fromisoformat(p["period_start"]), date.fromisoformat(p["period_end"])
        if previous is None or previous["utility"] != p["utility"]:
            previous, covered_until = p, end
            continue
        if start > covered_until + timedelta(days=1):
            findings.append(Finding(
                "period_gap", "warning",
                f"{p['utility']}: no bill covers {covered_until + timedelta(days=1)}..{start - timedelta(days=1)}",
                p["document_id"], p["period_id"]))
        elif start <= covered_until:
            findings.append(Finding(
                "period_overlap", "info",
                f"{p['utility']}: {p['original_name']} {p['period_start']}..{p['period_end']} overlaps "
                f"{previous['original_name']} {previous['period_start']}..{previous['period_end']}; the newer bill counts",
                p["document_id"], p["period_id"]))
        if end >= covered_until:
            previous, covered_until = p, end
    return findings


CHECKS = [_run_status, _bands, _unit_price, _coverage]


def run_checks(conn: sqlite3.Connection) -> list[Finding]:
    findings = [f for check in CHECKS for f in check(conn)]
    with conn:
        conn.execute("DELETE FROM check_results")
        conn.executemany(
            "INSERT INTO check_results (check_name, severity, document_id, period_id, message) VALUES (?, ?, ?, ?, ?)",
            [(f.check_name, f.severity, f.document_id, f.period_id, f.message) for f in findings],
        )
    return findings
