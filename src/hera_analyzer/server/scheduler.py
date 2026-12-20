"""The daily schedule of the sync job, in a background thread."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import datetime, time, timedelta

from hera_analyzer.jobs import SyncBusyError, SyncJob, Trigger

log = logging.getLogger(__name__)


def next_run(now: datetime, at: time) -> datetime:
    """Return the next time the daily schedule fires.

    Args:
        now: The current local time.
        at: The time of day to run at.

    Returns:
        Today at `at` if that is still ahead, else tomorrow at `at`.
    """
    today = datetime.combine(now.date(), at, tzinfo=now.tzinfo)
    return today if today > now else today + timedelta(days=1)


class DailyScheduler:
    """Runs a sync job every day at a set local time, until stopped."""

    def __init__(self, job: SyncJob, at: time, now: Callable[[], datetime] = datetime.now) -> None:
        """Schedule this job.

        Args:
            job: The job to run.
            at: The local time of day to run it at (the container's TZ).
            now: The clock; tests pass a fake.
        """
        self.job = job
        self.at = at
        self.now = now
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def next_run(self) -> datetime:
        """Return when the job runs next."""
        return next_run(self.now(), self.at)

    def start(self) -> None:
        """Start the background thread."""
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="hera-scheduler", daemon=True)
        self._thread.start()
        log.info("daily sync scheduled at %s; next run %s", self.at.strftime("%H:%M"), self.next_run)

    def stop(self) -> None:
        """Stop the background thread; a run in progress finishes on its own."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        """Wait for each scheduled time and run the job, until stopped."""
        while not self._stop.is_set():
            wait = (self.next_run - self.now()).total_seconds()
            # wake up at least hourly, so a changed clock (e.g. after the machine sleeps) is noticed
            if self._stop.wait(timeout=min(max(wait, 0), 3600)):
                return
            if wait > 3600:
                continue
            try:
                self.job.run(Trigger.SCHEDULE)
            except SyncBusyError:
                log.info("scheduled sync skipped: a manual one is running")
            except Exception:  # keep the schedule alive whatever a run does
                log.exception("scheduled sync failed")
