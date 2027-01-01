"""The sync job of `hera serve`: inbox import, portal sync, derived data and reports, recorded in sync_runs.

After each run it can send notifications (notify.py): a failed run, new check errors, new bills.

The daily schedule and the "Sync now" button both run it; a lock keeps two runs from
overlapping. Each run opens its own database connection, since it runs in its own thread.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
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
from hera_analyzer.sync import Download, PortalSync, SyncAction, human_size, readings_summary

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
    """A sync run, or other work on the archive, is already in progress."""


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


@dataclass(frozen=True, slots=True)
class ProgressSnapshot:
    """What a sync run was doing at one moment.

    Attributes:
        step: The current step, for people, e.g. "portal account casa: checking the bills".
        bills_listed: Bills the portal listed so far.
        bills_checked: Of those, the ones handled so far.
        downloaded: Bills downloaded so far.
        failed: Downloads that failed so far.
        refused: PDFs the portal refused to give so far (e.g. of older bills).
        size_bytes: The size of the PDFs downloaded so far.
        download_s: The time spent downloading them.
        elapsed_s: The time since the run started.
    """

    step: str
    bills_listed: int = 0
    bills_checked: int = 0
    downloaded: int = 0
    failed: int = 0
    refused: int = 0
    size_bytes: int = 0
    download_s: float = 0.0
    elapsed_s: float = 0.0

    @property
    def percent(self) -> int | None:
        """Return the share of the listed bills handled, or None before any is listed."""
        return round(100 * self.bills_checked / self.bills_listed) if self.bills_listed else None

    @property
    def size(self) -> str:
        """Return the size downloaded, for people."""
        return human_size(self.size_bytes)

    @property
    def speed(self) -> str | None:
        """Return the download speed, e.g. "240.0 KB/s", or None before any download."""
        return f"{human_size(self.size_bytes / self.download_s)}/s" if self.download_s > 0 else None


class SyncProgress:
    """The live progress of the running sync, written by its thread and read by the web pages.

    It is also a SyncObserver: PortalSync reports each listing, bill and download to it.
    Each step and download is logged, so the server's log shows what a run is doing.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        """Start idle.

        Args:
            clock: Measures the elapsed time; tests pass a fake.
        """
        self.clock = clock
        self._lock = threading.Lock()
        self._run_id = 0
        self._started = clock()
        self._state = ProgressSnapshot("waiting to start")

    def start(self, run_id: int) -> None:
        """Begin following a new run."""
        with self._lock:
            self._run_id = run_id
            self._started = self.clock()
            self._state = ProgressSnapshot("starting")

    def step(self, text: str) -> None:
        """Move to a new step; the counters are kept."""
        log.info("sync run %d: %s", self._run_id, text)
        with self._lock:
            self._state = replace(self._state, step=text)

    def bills_listed(self, count: int) -> None:
        """Note that a customer profile listed this many bills."""
        log.info("sync run %d: %d bill(s) listed", self._run_id, count)
        with self._lock:
            self._state = replace(self._state, bills_listed=self._state.bills_listed + count)

    def bill_checked(self) -> None:
        """Note that one listed bill was handled."""
        with self._lock:
            self._state = replace(self._state, bills_checked=self._state.bills_checked + 1)

    def bill_downloaded(self, download: Download) -> None:
        """Note one download: done, refused by the portal, or failed."""
        when = download.issued or "undated"
        services = ", ".join(download.services) or "no service listed"
        seconds = download.seconds or 0.0
        refused = download.action == SyncAction.UNAVAILABLE
        with self._lock:
            state = self._state
            if refused:
                self._state = replace(state, refused=state.refused + 1, download_s=state.download_s + seconds)
            elif download.size_bytes is None:
                self._state = replace(state, failed=state.failed + 1, download_s=state.download_s + seconds)
            else:
                self._state = replace(
                    state,
                    downloaded=state.downloaded + 1,
                    size_bytes=state.size_bytes + download.size_bytes,
                    download_s=state.download_s + seconds,
                )
        if refused:
            log.info(
                "sync run %d: no PDF for the bill of %s, %s (asked again at the next sync)",
                self._run_id,
                when,
                download.message,
            )
        elif download.size_bytes is None:
            log.warning("sync run %d: download of the bill of %s failed: %s", self._run_id, when, download.message)
        else:
            log.info(
                "sync run %d: downloaded the bill of %s (%s; %s in %.1f s)",
                self._run_id,
                when,
                services,
                human_size(download.size_bytes),
                seconds,
            )

    def snapshot(self) -> ProgressSnapshot:
        """Return the progress now."""
        with self._lock:
            return replace(self._state, elapsed_s=self.clock() - self._started)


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
        self.progress = SyncProgress()
        self._lock = threading.Lock()
        self._holder: str | None = None

    @property
    def running(self) -> bool:
        """Tell whether a sync run is in progress."""
        return self._holder == "sync"

    @property
    def busy_with(self) -> str | None:
        """Return what holds the archive now ("sync", "import", ...), or None."""
        return self._holder

    @contextmanager
    def exclusive(self, work: str) -> Iterator[None]:
        """Hold the archive for other work than a sync (an import, a reparse...).

        The web UI's actions write to the same database and archive as the sync: holding
        the job's lock keeps them from running at the same time.

        Args:
            work: What the work is, for people, e.g. "import".

        Raises:
            SyncBusyError: If a sync or other work holds the archive.
        """
        if not self._lock.acquire(blocking=False):
            raise SyncBusyError(f"{self._holder or 'other work'} is running; try again when it is over")
        self._holder = work
        try:
            yield
        finally:
            self._holder = None
            self._lock.release()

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
            raise SyncBusyError(f"{self._holder or 'a sync'} is already running")
        self._holder = "sync"
        try:
            database = Database.open(self.data.db_path)
            try:
                return self._run(database.conn, trigger)
            finally:
                database.conn.close()
        finally:
            self._holder = None
            self._lock.release()

    def _run(self, conn: sqlite3.Connection, trigger: Trigger) -> SyncRunResult:
        """Run the steps on an open connection; see run."""
        store = SyncRunStore(conn)
        notices = RunNotices(conn)
        last_document = notices.last_document()
        result = SyncRunResult(store.start(trigger))
        self.progress.start(result.run_id)
        log.info("sync run %d started (%s)", result.run_id, trigger)
        new_errors: set[tuple[str, str]] = set()
        try:
            importer = Importer(conn, self.data)
            self._import_inbox(importer, result)
            self._sync_portal(importer, result)
            self.progress.step("updating the daily usage, the checks and the reports")
            DailyUsage(conn).rebuild()
            previous_errors = notices.error_findings()
            findings = Checker(conn).run()
            new_errors = notices.error_findings() - previous_errors
            ReportWriter(conn).write(self.data.root / "report")
            errors = sum(f.severity == "error" for f in findings)
            if errors:
                result.lines.append(f"checks: {errors} error(s); see the Data Consistency page")
        except Exception as exc:  # the run is recorded as failed instead of killing the server's thread
            log.exception("sync run %d crashed", result.run_id)
            result.lines.append(f"the run stopped: {type(exc).__name__}: {exc}")
            result.state = RunState.FAILED
        if result.state == RunState.RUNNING:
            result.state = RunState.OK
        if self.notifier is not None:
            self.progress.step("sending the notifications")
        self._notify(notices, result, last_document, new_errors)
        store.finish(result)
        for line in result.lines:
            log.info("sync run %d: %s", result.run_id, line)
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
        self.progress.step("importing the inbox folder")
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
        for number, account in enumerate(accounts, start=1):
            self.progress.step(f"syncing portal account {account.name} ({number} of {len(accounts)})")
            try:
                report = PortalSync(importer, self.client_factory(), observer=self.progress).sync(account)
            except portal.PortalError as exc:
                result.lines.append(f"portal account {account.name}: FAILED {exc}")
                result.state = RunState.FAILED
                continue
            downloaded = report.actions[SyncAction.DOWNLOADED]
            failed = report.actions[SyncAction.FAILED]
            refused = sum(1 for d in report.downloads if d.action == SyncAction.UNAVAILABLE)
            result.downloaded += downloaded
            result.lines.append(
                f"portal account {account.name}: {report.listed} bill(s) listed, {downloaded} downloaded"
                + (f", {refused} PDF(s) refused by the portal" if refused else "")
                + (f", {failed} download(s) failed" if failed else "")
            )
            result.lines.append(f"portal account {account.name} readings: {readings_summary(report)}")
            result.lines.extend(f"portal account {account.name}: could not read the {e}" for e in report.reading_errors)
            if failed:
                result.state = RunState.FAILED
