"""Notifications after a sync run: failures, new check errors, new bills.

They are sent through Apprise (the `server` extra), which takes one URL per target:
`ntfy://topic`, `tgram://bot-token/chat-id`, `mailtos://user:password@example.com`, and
about a hundred more (https://github.com/caronc/apprise/wiki). Notification services are
third parties, so messages never carry a supply code (POD, PDR, contract number): a supply
is named by its label, or else by its utility.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

#: At most this many bills are listed in a "new bills" message; the rest are counted.
MAX_LISTED = 10


class NotifyEvent(StrEnum):
    """What a notification is about; HERA_NOTIFY_ON picks which ones are sent."""

    FAILURE = "failure"
    ERRORS = "errors"
    BILLS = "bills"


class NotifyLevel(StrEnum):
    """How a notification is shown (Apprise's notify types)."""

    INFO = "info"
    SUCCESS = "success"
    WARNING = "warning"
    FAILURE = "failure"


class NotifyError(RuntimeError):
    """A notification could not be sent, or the targets are not valid."""


@dataclass(frozen=True, slots=True)
class Notification:
    """One message to send.

    Attributes:
        event: What it is about.
        title: A short title.
        body: The text, plain, a few lines.
        level: How it is shown.
    """

    event: NotifyEvent
    title: str
    body: str
    level: NotifyLevel


class Notifier(Protocol):
    """Sends notifications somewhere."""

    def send(self, notification: Notification) -> None:
        """Send one notification.

        Raises:
            NotifyError: If it could not be sent.
        """


def parse_targets(text: str) -> list[str]:
    """Read notification target URLs: one per line or separated by spaces.

    A line starting with '#' is a comment; elsewhere '#' is kept, since URLs use it (e.g.
    `slack://.../#channel`).

    Args:
        text: The content of HERA_NOTIFY or of the HERA_NOTIFY_FILE file.

    Returns:
        The URLs, in order.
    """
    urls: list[str] = []
    for line in text.splitlines():
        if not line.lstrip().startswith("#"):
            urls.extend(line.split())
    return urls


def parse_events(text: str) -> frozenset[NotifyEvent]:
    """Read HERA_NOTIFY_ON: event names separated by commas.

    Args:
        text: E.g. "failure,errors".

    Returns:
        The events.

    Raises:
        ValueError: If a name is not an event.
    """
    names = [name.strip() for name in text.split(",") if name.strip()]
    try:
        return frozenset(NotifyEvent(name) for name in names)
    except ValueError:
        known = ", ".join(event.value for event in NotifyEvent)
        raise ValueError(f"HERA_NOTIFY_ON: use some of {known}, separated by commas (got {text!r})") from None


class AppriseNotifier:
    """Sends notifications to Apprise URLs."""

    def __init__(self, urls: Sequence[str]) -> None:
        """Check the URLs and get ready to send to all of them.

        Args:
            urls: Apprise URLs; at least one.

        Raises:
            NotifyError: If there is no URL or Apprise does not understand one (which one is
                not said: the URL may hold a password or token).
        """
        import apprise  # the server extra; imported here so the rest of hera works without it

        if not urls:
            raise NotifyError("no notification target given")
        self._apprise = apprise.Apprise()
        for number, url in enumerate(urls, 1):
            if not self._apprise.add(url):
                raise NotifyError(f"notification target {number} is not a URL Apprise knows")
        self._types = {
            NotifyLevel.INFO: apprise.NotifyType.INFO,
            NotifyLevel.SUCCESS: apprise.NotifyType.SUCCESS,
            NotifyLevel.WARNING: apprise.NotifyType.WARNING,
            NotifyLevel.FAILURE: apprise.NotifyType.FAILURE,
        }

    def __len__(self) -> int:
        """Return the number of targets."""
        return len(self._apprise)

    def send(self, notification: Notification) -> None:
        """Send to every target; see Notifier.send.

        Raises:
            NotifyError: If any target failed (Apprise logs which, without the URL).
        """
        sent = self._apprise.notify(
            title=notification.title, body=notification.body, notify_type=self._types[notification.level]
        )
        if not sent:
            raise NotifyError("a notification target refused the message or could not be reached")


class RunNotices:
    """Builds the notifications for a sync run from the database."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        """Read from this database.

        Args:
            conn: The database connection.
        """
        self.conn = conn

    def error_findings(self) -> set[tuple[str, str]]:
        """Return the error findings of the last check run, as (check, message) pairs."""
        rows = self.conn.execute("SELECT check_name, message FROM check_results WHERE severity = 'error'")
        return {(row[0], row[1]) for row in rows}

    def mask(self, text: str) -> str:
        """Replace every supply code in a text by the supply's label, or else its utility.

        Args:
            text: E.g. a check finding, which names supplies by label or code.

        Returns:
            The text without supply codes.
        """
        rows = self.conn.execute("SELECT code, label, utility FROM supplies WHERE code IS NOT NULL")
        # longest first, so a code that contains another one is replaced whole
        for code, label, utility in sorted(rows, key=lambda row: -len(row[0])):
            text = text.replace(code, label or f"({utility} supply)")
        return text

    def failure(self, lines: Iterable[str]) -> Notification:
        """Return the notification of a failed run.

        Args:
            lines: The run's lines (what each step did, and what failed).
        """
        body = self.mask("\n".join(lines)) or "no details"
        return Notification(NotifyEvent.FAILURE, "hera: sync failed", body, NotifyLevel.FAILURE)

    def new_errors(self, findings: Iterable[tuple[str, str]]) -> Notification:
        """Return the notification of check errors the previous run did not have.

        Args:
            findings: The new (check, message) pairs.
        """
        found = sorted(findings)
        body = "\n".join(self.mask(f"[{check}] {message}") for check, message in found)
        return Notification(NotifyEvent.ERRORS, f"hera: {len(found)} new check error(s)", body, NotifyLevel.WARNING)

    def last_document(self) -> int:
        """Return the id of the newest archived document (0 for none): bills after it are new."""
        return int(self.conn.execute("SELECT COALESCE(MAX(id), 0) FROM documents").fetchone()[0])

    def new_bills(self, after: int) -> Notification | None:
        """Return the notification of the bills archived after a document, or None if there are none.

        Args:
            after: A document id, from last_document() when the run started.
        """
        rows = self.conn.execute(
            "SELECT p.utility, s.label, p.kind, p.period_start, p.period_end, p.quantity, p.unit, p.total_eur"
            " FROM v_periods p JOIN documents d ON d.id = p.document_id"
            " LEFT JOIN supplies s ON s.id = p.supply_id"
            " WHERE d.id > ? ORDER BY p.period_start, p.utility",
            (after,),
        ).fetchall()
        documents = self.conn.execute("SELECT COUNT(*) FROM documents WHERE id > ?", (after,)).fetchone()[0]
        if not documents:
            return None
        lines = [self._period_line(row) for row in rows[:MAX_LISTED]]
        if len(rows) > MAX_LISTED:
            lines.append(f"... and {len(rows) - MAX_LISTED} more period(s): see the Periods page")
        if not rows:
            lines.append("no billed period could be read from them: see the Data Consistency page")
        return Notification(NotifyEvent.BILLS, f"hera: {documents} new bill(s)", "\n".join(lines), NotifyLevel.INFO)

    @staticmethod
    def _period_line(row: sqlite3.Row) -> str:
        """Describe one billed period in a line, e.g. "electricity Casa 2025-11-01..2025-12-31: 567 kWh, 153.11 EUR"."""
        utility, label, kind, start, end, quantity, unit, total = row
        name = f"{utility} {label}" if label else utility
        what = "adjustment" if kind == "adjustment" else (f"{quantity:g} {unit}" if quantity is not None else "?")
        cost = f"{total:.2f} EUR" if total is not None else "cost not read"
        return f"{name} {start}..{end}: {what}, {cost}"
