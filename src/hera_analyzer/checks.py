"""Consistency checks on the current data (`hera check`), stored in check_results.

error:   data is missing or unusable (a PDF that failed to parse)
warning: data is probably wrong or incomplete; look at the bill
info:    worth knowing, usually fine (e.g. a bill that corrects the previous one's estimate)
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta

from hera_analyzer.parsing import all_parsers

# Plausible all-in price range per unit; outside it a value was probably misread.
PRICE_RANGE_EUR = {"kWh": (0.05, 1.50), "Smc": (0.20, 4.00), "mc": (0.80, 8.00)}
# Below this consumption fixed charges dominate the price per unit, so it is not checked
# (e.g. 3 Smc of gas in a summer month cost 20 EUR).
PRICE_MIN_QUANTITY = {"kWh": 50, "Smc": 20, "mc": 10}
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
    """Failed and partial runs. A parser that found nothing is normal (an electricity-only
    PDF has no gas bill) unless no parser found anything in the document."""
    findings = []
    for r in conn.execute(
        "SELECT r.document_id, r.parser, r.status, r.message, d.original_name"
        " FROM v_current_runs r JOIN documents d ON d.id = r.document_id"
        " WHERE r.status IN ('failed', 'partial') ORDER BY d.original_name, r.parser"
    ):
        severity = {"failed": "error", "partial": "warning"}[r["status"]]
        findings.append(Finding(f"parse_{r['status']}", severity,
                                f"{r['original_name']} ({r['parser']}): {r['message'] or r['status']}",
                                document_id=r["document_id"]))
    for r in conn.execute(
        "SELECT d.id, d.original_name FROM documents d"
        " WHERE NOT EXISTS (SELECT 1 FROM v_current_runs r WHERE r.document_id = d.id AND r.status <> 'not_applicable')"
        "   AND EXISTS (SELECT 1 FROM v_current_runs r WHERE r.document_id = d.id)"
        " ORDER BY d.original_name"
    ):
        findings.append(Finding("parse_nothing_found", "warning",
                                f"{r['original_name']}: no parser recognised a bill in it", document_id=r["id"]))
    return findings


def _stale_runs(conn) -> list[Finding]:
    """Documents read by an older version of a parser, or not yet by a newer parser."""
    stale: set[int] = set()
    for parser in all_parsers():
        stale.update(row[0] for row in conn.execute(
            "SELECT d.id FROM documents d WHERE NOT EXISTS (SELECT 1 FROM v_current_runs r"
            " WHERE r.document_id = d.id AND r.parser = ? AND r.parser_version >= ?)",
            (parser.name, parser.version),
        ))
    if not stale:
        return []
    return [Finding("parser_outdated", "warning",
                    f"{len(stale)} document(s) not read yet by the current parsers; run `hera reparse`")]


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
        if not low_high or p["quantity"] < PRICE_MIN_QUANTITY.get(p["unit"], 0):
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
    """Gaps and overlaps between consecutive periods of the same supply (adjustments and
    cancelled bills aside)."""
    findings = []
    rows = conn.execute(
        "SELECT * FROM v_periods WHERE kind = 'usage'"
        " AND period_id NOT IN (SELECT period_id FROM v_duplicate_periods)"
        " AND period_id NOT IN (SELECT period_id FROM v_cancelled_periods)"
        " ORDER BY supply_id, period_start, period_end"
    ).fetchall()
    previous = None
    covered_until: date | None = None
    for p in rows:
        start, end = date.fromisoformat(p["period_start"]), date.fromisoformat(p["period_end"])
        if previous is None or previous["supply_id"] != p["supply_id"]:
            previous, covered_until = p, end
            continue
        if start > covered_until + timedelta(days=1):
            findings.append(Finding(
                "period_gap", "warning",
                f"{p['utility']} {p['supply_name']}: no bill covers {covered_until + timedelta(days=1)}..{start - timedelta(days=1)}",
                p["document_id"], p["period_id"]))
        elif start <= covered_until:
            findings.append(Finding(
                "period_overlap", "info",
                f"{p['utility']} {p['supply_name']}: {p['original_name']} {p['period_start']}..{p['period_end']} overlaps "
                f"{previous['original_name']} {previous['period_start']}..{previous['period_end']}; both count "
                f"(the newer bill nets out what the older one estimated)",
                p["document_id"], p["period_id"]))
        if end >= covered_until:
            previous, covered_until = p, end
    return findings


def _duplicates(conn) -> list[Finding]:
    findings = []
    for r in conn.execute(
        "SELECT p.*, o.original_name AS original FROM v_duplicate_periods x"
        " JOIN v_periods p ON p.period_id = x.period_id JOIN v_periods o ON o.period_id = x.duplicate_of"
        " ORDER BY p.original_name"
    ):
        findings.append(Finding(
            "duplicate_bill", "warning",
            f"{r['original_name']} {r['period_start']}..{r['period_end']} repeats {r['original']}; counted once",
            r["document_id"], r["period_id"]))
    return findings


def _portal(conn) -> list[Finding]:
    """Cancelled bills (left out of the totals) and portal bills that are not in the archive."""
    findings = []
    for r in conn.execute(
        "SELECT p.*, c.reversion_state FROM v_cancelled_periods c JOIN v_periods p ON p.period_id = c.period_id"
        " ORDER BY p.utility, p.period_start"
    ):
        findings.append(Finding(
            "cancelled_bill", "info",
            f"{r['original_name']} {r['utility']} {r['period_start']}..{r['period_end']}: cancelled by Hera "
            f"({r['reversion_state']}); not counted", r["document_id"], r["period_id"]))
    for r in conn.execute(
        "SELECT * FROM portal_bills WHERE status IN ('unavailable', 'failed') ORDER BY account, issue_date"
    ):
        services = ", ".join(row[0] for row in conn.execute(
            "SELECT DISTINCT type FROM portal_bill_services WHERE portal_bill_id = ? ORDER BY type", (r["id"],)))
        # no PDF on offer is Hera's choice, usually for old bills (the gap check covers the
        # consequence); a failed download is worth a look
        unavailable = r["status"] == "unavailable"
        what = "the portal offers no PDF" if unavailable else f"download failed: {r['message']}"
        findings.append(Finding(
            "portal_bill_missing", "info" if unavailable else "warning",
            f"account {r['account']}: bill issued {r['issue_date'] or '?'} ({services or 'no service listed'}) "
            f"is not in the archive; {what}"))
    return findings


CHECKS = [_stale_runs, _run_status, _bands, _unit_price, _coverage, _duplicates, _portal]


def run_checks(conn: sqlite3.Connection) -> list[Finding]:
    findings = [f for check in CHECKS for f in check(conn)]
    with conn:
        conn.execute("DELETE FROM check_results")
        conn.executemany(
            "INSERT INTO check_results (check_name, severity, document_id, period_id, message) VALUES (?, ?, ?, ?, ?)",
            [(f.check_name, f.severity, f.document_id, f.period_id, f.message) for f in findings],
        )
    return findings
