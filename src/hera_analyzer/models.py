"""Closed sets of names shared across the program.

Each enum is a `StrEnum`: its members compare equal to, format as and are stored in the
database as their plain string values, so the schema and the command output do not change.
"""

from __future__ import annotations

from enum import StrEnum


class Utility(StrEnum):
    """A utility service whose bills the program reads."""

    ELECTRICITY = "electricity"
    GAS = "gas"
    WATER = "water"


class PeriodKind(StrEnum):
    """What a billed period holds."""

    USAGE = "usage"
    """Consumption billed for the period."""
    ADJUSTMENT = "adjustment"
    """A cost with no consumption (e.g. "Altre partite" charged by a regulator's decision)."""


class RunStatus(StrEnum):
    """Outcome of one parser on one document."""

    OK = "ok"
    PARTIAL = "partial"
    NOT_APPLICABLE = "not_applicable"
    FAILED = "failed"


class Severity(StrEnum):
    """How serious a check finding is."""

    ERROR = "error"
    """Data is missing or unusable (a PDF that failed to parse)."""
    WARNING = "warning"
    """Data is probably wrong or incomplete; look at the bill."""
    INFO = "info"
    """Worth knowing, usually fine (e.g. a bill that corrects the previous one's estimate)."""

    @property
    def rank(self) -> int:
        """Return the sort rank: errors first, then warnings, then info."""
        return list(Severity).index(self)


class DocumentSource(StrEnum):
    """Where an archived PDF came from."""

    FOLDER = "folder"
    PORTAL = "portal"
    EMAIL = "email"


class ReadingKind(StrEnum):
    """Whether a meter reading or a portal usage entry was read on the meter or estimated."""

    ACTUAL = "actual"
    ESTIMATED = "estimated"
    UNKNOWN = "unknown"


class UsageSource(StrEnum):
    """Where a day of daily_usage comes from: a bill, or the portal where no bill covers it."""

    BILL = "bill"
    USAGE_HISTORY = "usage_history"
    METER_READINGS = "meter_readings"


# the unit of each utility on Hera's bills (and of its readings: gas meters count m3, taken as Smc)
UTILITY_UNIT = {Utility.ELECTRICITY: "kWh", Utility.GAS: "Smc", Utility.WATER: "mc"}
