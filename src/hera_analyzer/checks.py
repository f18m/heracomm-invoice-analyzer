"""Consistency checks on the current data (`hera check`), stored in check_results.

Each check is a class with a name and a `run` method; `Checker` runs them all and stores
what they find. See `Severity` for what each severity means.
"""

from __future__ import annotations

import sqlite3
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date, timedelta
from typing import ClassVar

from hera_analyzer.models import RunStatus, Severity
from hera_analyzer.parsing import BillParser, all_parsers

# Plausible all-in price range per unit; outside it a value was probably misread.
PRICE_RANGE_EUR = {"kWh": (0.05, 1.50), "Smc": (0.20, 4.00), "mc": (0.80, 8.00)}
# Below this consumption fixed charges dominate the price per unit, so it is not checked
# (e.g. 3 Smc of gas in a summer month cost 20 EUR).
PRICE_MIN_QUANTITY = {"kWh": 50, "Smc": 20, "mc": 10}
# Tolerance when comparing amounts read from the bill (rounding on the bill itself).
KWH_TOLERANCE = 1.0


@dataclass(frozen=True, slots=True)
class Finding:
    """Something a check found.

    Attributes:
        check_name: What kind of finding it is, e.g. period_gap.
        severity: How serious it is.
        message: What was found, for people.
        document_id: The document concerned, if any.
        period_id: The billed period concerned, if any.
    """

    check_name: str
    severity: Severity
    message: str
    document_id: int | None = None
    period_id: int | None = None


class Check(ABC):
    """One consistency check over the database."""

    @abstractmethod
    def run(self, conn: sqlite3.Connection) -> list[Finding]:
        """Look at the data and report what is wrong or worth knowing.

        Args:
            conn: The database connection.

        Returns:
            The findings, possibly none.
        """


class RunStatusCheck(Check):
    """Failed and partial parser runs, and documents in which no parser found anything.

    A parser that found nothing is normal (an electricity-only PDF has no gas bill) unless
    no parser found anything in the document.
    """

    SEVERITY: ClassVar[dict[RunStatus, Severity]] = {
        RunStatus.FAILED: Severity.ERROR,
        RunStatus.PARTIAL: Severity.WARNING,
    }

    def run(self, conn: sqlite3.Connection) -> list[Finding]:
        """Report the failed and partial runs; see Check.run."""
        findings = []
        for r in conn.execute(
            "SELECT r.document_id, r.parser, r.status, r.message, d.original_name"
            " FROM v_current_runs r JOIN documents d ON d.id = r.document_id"
            " WHERE r.status IN ('failed', 'partial') ORDER BY d.original_name, r.parser"
        ):
            findings.append(
                Finding(
                    f"parse_{r['status']}",
                    self.SEVERITY[RunStatus(r["status"])],
                    f"{r['original_name']} ({r['parser']}): {r['message'] or r['status']}",
                    document_id=r["document_id"],
                )
            )
        for r in conn.execute(
            "SELECT d.id, d.original_name FROM documents d"
            " WHERE NOT EXISTS (SELECT 1 FROM v_current_runs r"
            "                   WHERE r.document_id = d.id AND r.status <> 'not_applicable')"
            "   AND EXISTS (SELECT 1 FROM v_current_runs r WHERE r.document_id = d.id)"
            " ORDER BY d.original_name"
        ):
            findings.append(
                Finding(
                    "parse_nothing_found",
                    Severity.WARNING,
                    f"{r['original_name']}: no parser recognised a bill in it",
                    document_id=r["id"],
                )
            )
        return findings


class StaleRunsCheck(Check):
    """Documents read by an older version of a parser, or not yet by a newer parser."""

    def __init__(self, parsers: list[BillParser] | None = None) -> None:
        """Compare with these parsers.

        Args:
            parsers: The current parsers (default: all of them).
        """
        self.parsers = all_parsers() if parsers is None else parsers

    def run(self, conn: sqlite3.Connection) -> list[Finding]:
        """Report how many documents need `hera reparse`; see Check.run."""
        stale: set[int] = set()
        for parser in self.parsers:
            stale.update(
                row[0]
                for row in conn.execute(
                    "SELECT d.id FROM documents d WHERE NOT EXISTS (SELECT 1 FROM v_current_runs r"
                    " WHERE r.document_id = d.id AND r.parser = ? AND r.parser_version >= ?)",
                    (parser.name, parser.version),
                )
            )
        if not stale:
            return []
        return [
            Finding(
                "parser_outdated",
                Severity.WARNING,
                f"{len(stale)} document(s) not read yet by the current parsers; run `hera reparse`",
            )
        ]


class BandsCheck(Check):
    """Electricity periods whose F1 and F2+F3 kWh do not add up to the total."""

    def run(self, conn: sqlite3.Connection) -> list[Finding]:
        """Compare the bands with the total; see Check.run."""
        findings = []
        for p in conn.execute(
            "SELECT * FROM v_electricity_periods WHERE f1_kwh IS NOT NULL AND f23_kwh IS NOT NULL"
            " AND quantity IS NOT NULL"
        ):
            if abs(p["f1_kwh"] + p["f23_kwh"] - p["quantity"]) > KWH_TOLERANCE:
                findings.append(
                    Finding(
                        "kwh_bands_sum",
                        Severity.WARNING,
                        f"{p['original_name']} {p['period_start']}..{p['period_end']}: F1 {p['f1_kwh']:g} + F2+F3 "
                        f"{p['f23_kwh']:g} kWh differs from the total {p['quantity']:g} kWh",
                        p["document_id"],
                        p["period_id"],
                    )
                )
        return findings


class UnitPriceCheck(Check):
    """Periods whose price per unit is implausible: a value was probably misread."""

    def run(self, conn: sqlite3.Connection) -> list[Finding]:
        """Compare each period's price per unit with PRICE_RANGE_EUR; see Check.run."""
        findings = []
        for p in conn.execute("SELECT * FROM v_periods WHERE quantity > 0 AND total_eur IS NOT NULL"):
            low_high = PRICE_RANGE_EUR.get(p["unit"])
            if not low_high or p["quantity"] < PRICE_MIN_QUANTITY.get(p["unit"], 0):
                continue
            price = p["total_eur"] / p["quantity"]
            if not low_high[0] <= price <= low_high[1]:
                findings.append(
                    Finding(
                        "unit_price",
                        Severity.WARNING,
                        f"{p['original_name']} {p['period_start']}..{p['period_end']}: {price:.3f} EUR/{p['unit']} "
                        f"is outside {low_high[0]}-{low_high[1]} ({p['total_eur']:g} EUR / {p['quantity']:g} "
                        f"{p['unit']})",
                        p["document_id"],
                        p["period_id"],
                    )
                )
        return findings


class CoverageCheck(Check):
    """Gaps and overlaps between consecutive periods of a supply.

    Adjustments, duplicates and cancelled bills are left aside. A gap says how many of its
    days the portal's usage history or meter readings filled (daily_usage must be up to date).
    """

    def run(self, conn: sqlite3.Connection) -> list[Finding]:
        """Walk each supply's periods in order; see Check.run."""
        findings = []
        rows = conn.execute(
            "SELECT * FROM v_periods WHERE kind = 'usage'"
            " AND period_id NOT IN (SELECT period_id FROM v_duplicate_periods)"
            " AND period_id NOT IN (SELECT period_id FROM v_cancelled_periods)"
            " ORDER BY supply_id, period_start, period_end"
        ).fetchall()
        previous: sqlite3.Row | None = None
        covered_until = date.min
        for p in rows:
            start, end = date.fromisoformat(p["period_start"]), date.fromisoformat(p["period_end"])
            if previous is None or previous["supply_id"] != p["supply_id"]:
                previous, covered_until = p, end
                continue
            if start > covered_until + timedelta(days=1):
                first, last = covered_until + timedelta(days=1), start - timedelta(days=1)
                filled = conn.execute(
                    "SELECT COUNT(DISTINCT day) FROM daily_usage WHERE supply_id = ? AND source <> 'bill'"
                    " AND day BETWEEN ? AND ?",
                    (p["supply_id"], first.isoformat(), last.isoformat()),
                ).fetchone()[0]
                days = (last - first).days + 1
                note = f" ({filled} of its {days} days filled from the portal)" if filled else ""
                findings.append(
                    Finding(
                        "period_gap",
                        Severity.WARNING,
                        f"{p['utility']} {p['supply_name']}: no bill covers {first}..{last}{note}",
                        p["document_id"],
                        p["period_id"],
                    )
                )
            elif start <= covered_until:
                findings.append(
                    Finding(
                        "period_overlap",
                        Severity.INFO,
                        f"{p['utility']} {p['supply_name']}: {p['original_name']} {p['period_start']}.."
                        f"{p['period_end']} overlaps {previous['original_name']} {previous['period_start']}.."
                        f"{previous['period_end']}; both count (the newer bill nets out what the older one estimated)",
                        p["document_id"],
                        p["period_id"],
                    )
                )
            if end >= covered_until:
                previous, covered_until = p, end
        return findings


class DuplicatesCheck(Check):
    """Bills imported twice (the same bill in two different files); they count once."""

    def run(self, conn: sqlite3.Connection) -> list[Finding]:
        """Report each duplicate period; see Check.run."""
        return [
            Finding(
                "duplicate_bill",
                Severity.WARNING,
                f"{r['original_name']} {r['period_start']}..{r['period_end']} repeats {r['original']}; counted once",
                r["document_id"],
                r["period_id"],
            )
            for r in conn.execute(
                "SELECT p.*, o.original_name AS original FROM v_duplicate_periods x"
                " JOIN v_periods p ON p.period_id = x.period_id JOIN v_periods o ON o.period_id = x.duplicate_of"
                " ORDER BY p.original_name"
            )
        ]


class PortalCheck(Check):
    """Cancelled bills (left out of the totals) and portal bills that are not in the archive."""

    def run(self, conn: sqlite3.Connection) -> list[Finding]:
        """Report cancelled and missing portal bills; see Check.run."""
        findings = [
            Finding(
                "cancelled_bill",
                Severity.INFO,
                f"{r['original_name']} {r['utility']} {r['period_start']}..{r['period_end']}: cancelled by Hera "
                f"({r['reversion_state']}); not counted",
                r["document_id"],
                r["period_id"],
            )
            for r in conn.execute(
                "SELECT p.*, c.reversion_state FROM v_cancelled_periods c JOIN v_periods p ON p.period_id = c.period_id"
                " ORDER BY p.utility, p.period_start"
            )
        ]
        for r in conn.execute(
            "SELECT * FROM portal_bills WHERE status IN ('unavailable', 'failed') ORDER BY account, issue_date"
        ):
            services = ", ".join(
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT type FROM portal_bill_services WHERE portal_bill_id = ? ORDER BY type", (r["id"],)
                )
            )
            # no PDF on offer (or refused when asked) is Hera's choice, usually for old bills: the
            # gap check covers the consequence; a failed download is worth a look
            unavailable = r["status"] == "unavailable"
            if unavailable:
                what = f"the portal offers no PDF ({r['message']})" if r["message"] else "the portal offers no PDF"
            else:
                what = f"download failed: {r['message']}"
            findings.append(
                Finding(
                    "portal_bill_missing",
                    Severity.INFO if unavailable else Severity.WARNING,
                    f"account {r['account']}: bill issued {r['issue_date'] or '?'} "
                    f"({services or 'no service listed'}) is not in the archive; {what}",
                )
            )
        return findings


class Checker:
    """Runs the checks and stores their findings in check_results."""

    def __init__(self, conn: sqlite3.Connection, checks: list[Check] | None = None) -> None:
        """Work on this database.

        Args:
            conn: The database connection.
            checks: The checks to run, in order (default: all of them).
        """
        self.conn = conn
        self.checks = self.default_checks() if checks is None else checks

    @classmethod
    def default_checks(cls) -> list[Check]:
        """Return every check, in the order their findings are listed."""
        return [
            StaleRunsCheck(),
            RunStatusCheck(),
            BandsCheck(),
            UnitPriceCheck(),
            CoverageCheck(),
            DuplicatesCheck(),
            PortalCheck(),
        ]

    def run(self) -> list[Finding]:
        """Run every check and replace the stored findings with the new ones.

        Returns:
            The findings.
        """
        findings = [f for check in self.checks for f in check.run(self.conn)]
        with self.conn:
            self.conn.execute("DELETE FROM check_results")
            self.conn.executemany(
                "INSERT INTO check_results (check_name, severity, document_id, period_id, message)"
                " VALUES (?, ?, ?, ?, ?)",
                [(f.check_name, str(f.severity), f.document_id, f.period_id, f.message) for f in findings],
            )
        return findings
