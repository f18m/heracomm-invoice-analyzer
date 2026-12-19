"""The sync job of `hera serve`: inbox import, portal sync, derived data and reports, recorded in sync_runs.

After each run it can send notifications (notify.py): a failed run, new check errors, new bills.

The daily schedule and the "Sync now" button both run it; a lock keeps two runs from
overlapping. Each run opens its own database connection, since it runs in its own thread.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from hera_analyzer import portal
from hera_analyzer.analysis import DailyUsage
from hera_analyzer.checks import Checker
from hera_analyzer.config import DataDir
from hera_analyzer.db import Database
from hera_analyzer.importer import Importer, inserted_id, utc_now
from hera_analyzer.models import DocumentSource
from hera_analyzer.notify import Notification, Notifier, NotifyError, NotifyEvent, RunNotices
from hera_analyzer.report import ReportWriter
from hera_analyzer.sync import PortalSync, SyncAction

log = logging.getLogger(__name__)


class Trigger(StrEnum):
    """What started a sync run."""

    SCHEDULE = "schedule"
    MANUAL = "manual"


class RunState(StrEnum):
    """The state of a sync run."""

    RUNNING = "running"
    OK = "ok"
    FAILED = "failed"


class SyncBusyError(RuntimeError):
    """A sync run is already in progress."""


@dataclass(slots=True)
class SyncRunResult:
    """What one sync run did.

    Attributes:
        run_id: Its row in sync_runs.
        state: OK, or FAILED if anything went wrong.
        inbox_imported: New PDFs imported from the inbox folder.
        downloaded: Bills downloaded from the portal.
        lines: One line per account or problem, for people; never personal data.
    """

    run_id: int
    state: RunState = RunState.RUNNING
    inbox_imported: int = 0
    downloaded: int = 0
    lines: list[str] = field(default_factory=list)


class SyncRunStore:
    """Owns the sync_runs table."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        """Work on this database.

        Args:
            conn: The database connection.
        """
        self.conn = conn

    def start(self, trigger: Trigger) -> int:
        """Record a run that starts now.

        Args:
            trigger: What started it.

        Returns:
            The run's id.
        """
        with self.conn:
            return inserted_id(
                self.conn.execute(
                    "INSERT INTO sync_runs (trigger, started_at, status) VALUES (?, ?, ?)",
                    (trigger, utc_now(), RunState.RUNNING),
                )
            )

    def finish(self, result: SyncRunResult) -> None:
        """Record how a run ended.

        Args:
            result: The run's result.
        """
        with self.conn:
            self.conn.execute(
                "UPDATE sync_runs SET finished_at = ?, status = ?, inbox_imported = ?, downloaded = ?, message = ?"
                " WHERE id = ?",
                (
                    utc_now(),
                    result.state,
                    result.inbox_imported,
                    result.downloaded,
                    "\n".join(result.lines) or None,
                    result.run_id,
                ),
            )

    def close_interrupted(self) -> int:
        """Mark as failed the runs left running when the server stopped.

        Returns:
            How many runs were closed.
        """
        with self.conn:
            return self.conn.execute(
                "UPDATE sync_runs SET status = ?, finished_at = ?, message = ? WHERE status = ?",
                (RunState.FAILED, utc_now(), "the server stopped during the run", RunState.RUNNING),
            ).rowcount

    def recent(self, limit: int = 20) -> list[sqlite3.Row]:
        """Return the latest runs, newest first.

        Args:
            limit: How many.

        Returns:
            Rows of v_sync_runs.
        """
        return self.conn.execute("SELECT * FROM v_sync_runs LIMIT ?", (limit,)).fetchall()


class SyncJob:
    """One sync of everything: the inbox folder, then every portal account.

    A missing portal.toml and HERA_EMAIL is not an error: the portal step is skipped, so
    the server is useful with the inbox alone.
    """

    def __init__(
        self,
        data: DataDir,
        inbox: Path | None = None,
        client_factory: Callable[[], portal.PortalClient] = portal.PortalClient,
        notifier: Notifier | None = None,
        notify_on: frozenset[NotifyEvent] = frozenset(NotifyEvent),
    ) -> None:
        """Sync into this data folder.

        Args:
            data: The data folder.
            inbox: A folder whose PDFs are imported at each run (already imported ones are
                skipped by content); None for no inbox.
            client_factory: Makes a portal client per account; tests pass a fake.
            notifier: Where to send notifications after each run; None for none.
            notify_on: Which events are notified.
        """
        self.data = data
        self.inbox = inbox
        self.client_factory = client_factory
        self.notifier = notifier
        self.notify_on = notify_on
        self._lock = threading.Lock()

    @property
    def running(self) -> bool:
        """Tell whether a run is in progress."""
        return self._lock.locked()

    def run(self, trigger: Trigger) -> SyncRunResult:
        """Run one sync and record it.

        Args:
            trigger: What started it.

        Returns:
            The run's result.

        Raises:
            SyncBusyError: If a run is already in progress.
        """
        if not self._lock.acquire(blocking=False):
            raise SyncBusyError("a sync is already running")
        try:
            database = Database.open(self.data.db_path)
            try:
                return self._run(database.conn, trigger)
            finally:
                database.conn.close()
        finally:
            self._lock.release()

    def _run(self, conn: sqlite3.Connection, trigger: Trigger) -> SyncRunResult:
        """Run the steps on an open connection; see run."""
        store = SyncRunStore(conn)
        notices = RunNotices(conn)
        last_document = notices.last_document()
        result = SyncRunResult(store.start(trigger))
        log.info("sync run %d started (%s)", result.run_id, trigger)
        new_errors: set[tuple[str, str]] = set()
        try:
            importer = Importer(conn, self.data)
            self._import_inbox(importer, result)
            self._sync_portal(importer, result)
            DailyUsage(conn).rebuild()
            previous_errors = notices.error_findings()
            findings = Checker(conn).run()
            new_errors = notices.error_findings() - previous_errors
            ReportWriter(conn).write(self.data.root / "report")
            errors = sum(f.severity == "error" for f in findings)
            if errors:
                result.lines.append(f"checks: {errors} error(s); see the Checks page")
        except Exception as exc:  # the run is recorded as failed instead of killing the server's thread
            log.exception("sync run %d crashed", result.run_id)
            result.lines.append(f"the run stopped: {type(exc).__name__}: {exc}")
            result.state = RunState.FAILED
        if result.state == RunState.RUNNING:
            result.state = RunState.OK
        self._notify(notices, result, last_document, new_errors)
        store.finish(result)
        log.info("sync run %d finished: %s", result.run_id, result.state)
        return result

    def _notify(
        self, notices: RunNotices, result: SyncRunResult, last_document: int, new_errors: set[tuple[str, str]]
    ) -> None:
        """Send the run's notifications; a failure to send is noted in the run, never fatal.

        Args:
            notices: Builds the messages.
            result: The run's result, finished.
            last_document: The newest document before the run.
            new_errors: Check errors the previous run did not have.
        """
        if self.notifier is None:
            return
        wanted: list[Notification | None] = []
        if result.state == RunState.FAILED and NotifyEvent.FAILURE in self.notify_on:
            wanted.append(notices.failure(result.lines))
        if new_errors and NotifyEvent.ERRORS in self.notify_on:
            wanted.append(notices.new_errors(new_errors))
        if NotifyEvent.BILLS in self.notify_on:
            wanted.append(notices.new_bills(last_document))
        for notification in filter(None, wanted):
            try:
                self.notifier.send(notification)
            except NotifyError as exc:
                log.warning("sync run %d: %s notification not sent: %s", result.run_id, notification.event, exc)
                result.lines.append(f"notify: {notification.event} notification not sent: {exc}")
            else:
                result.lines.append(f"notify: {notification.event} notification sent")

    def _import_inbox(self, importer: Importer, result: SyncRunResult) -> None:
        """Import the inbox folder's new PDFs."""
        if self.inbox is None:
            return
        if not self.inbox.is_dir():
            result.lines.append(f"inbox: {self.inbox} is not a folder")
            result.state = RunState.FAILED
            return
        report = importer.import_paths([self.inbox], source=DocumentSource.FOLDER)
        result.inbox_imported = len(report.imported)
        result.lines.append(f"inbox: {len(report.imported)} new PDF(s), {len(report.duplicates)} already imported")

    def _sync_portal(self, importer: Importer, result: SyncRunResult) -> None:
        """Sync every portal account; a failing account does not stop the others."""
        try:
            accounts = portal.load_accounts(self.data.root / portal.CONFIG_NAME)
        except (ValueError, OSError) as exc:
            if not (self.data.root / portal.CONFIG_NAME).exists():
                result.lines.append("portal: no portal.toml and no HERA_EMAIL/HERA_PASSWORD; skipped")
                return
            result.lines.append(f"portal: {exc}")
            result.state = RunState.FAILED
            return
        for account in accounts:
            try:
                report = PortalSync(importer, self.client_factory()).sync(account)
            except portal.PortalError as exc:
                result.lines.append(f"portal account {account.name}: FAILED {exc}")
                result.state = RunState.FAILED
                continue
            downloaded = report.actions[SyncAction.DOWNLOADED]
            failed = report.actions[SyncAction.FAILED]
            result.downloaded += downloaded
            result.lines.append(
                f"portal account {account.name}: {report.listed} bill(s) listed, {downloaded} downloaded"
                + (f", {failed} download(s) failed" if failed else "")
            )
            if failed:
                result.state = RunState.FAILED
