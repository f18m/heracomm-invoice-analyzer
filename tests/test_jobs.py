"""The sync job of `hera serve` and its daily schedule. All data is made up."""

import threading
from datetime import date, datetime, time

import pytest

from conftest import legacy_bill, make_pdf
from hera_analyzer.jobs import RunState, SyncBusyError, SyncJob, SyncProgress, SyncRunStore, Trigger
from hera_analyzer.server.scheduler import DailyScheduler, next_run
from hera_analyzer.sync import Download, human_size
from test_sync import EMAIL, hera_portal, import_by_hand, readings_portal, standard_portal  # noqa: F401 (hera_portal is a fixture)


@pytest.fixture
def no_portal(monkeypatch):
    """Remove the portal credentials from the environment."""
    for name in ("HERA_EMAIL", "HERA_PASSWORD", "HERA_PASSWORD_FILE"):
        monkeypatch.delenv(name, raising=False)


def test_inbox_only_run_imports_and_skips_the_portal(data, tmp_path, no_portal):
    """Import the inbox's PDFs and skip the portal when no account is set up."""
    make_pdf(tmp_path / "inbox" / "a.pdf", [legacy_bill()])
    job = SyncJob(data, tmp_path / "inbox")

    first = job.run(Trigger.MANUAL)
    assert (first.state, first.inbox_imported, first.downloaded) == (RunState.OK, 1, 0)
    assert "portal: no portal.toml and no HERA_EMAIL/HERA_PASSWORD; skipped" in first.lines
    assert (data.root / "report").is_dir()

    second = job.run(Trigger.SCHEDULE)
    assert second.inbox_imported == 0
    assert "inbox: 0 new PDF(s), 1 already imported" in second.lines


def test_runs_are_recorded(data, conn, tmp_path, no_portal):
    """Record each run with its trigger, state and counts, newest first."""
    (tmp_path / "inbox").mkdir()
    job = SyncJob(data, tmp_path / "inbox")
    job.run(Trigger.SCHEDULE)
    job.run(Trigger.MANUAL)
    runs = SyncRunStore(conn).recent()
    assert [(r["trigger"], r["status"]) for r in runs] == [("manual", "ok"), ("schedule", "ok")]
    assert all(r["finished_at"] and r["duration_s"] is not None for r in runs)


def test_missing_inbox_fails_the_run(data, tmp_path, no_portal):
    """Fail the run, without crashing, when the inbox folder is missing."""
    result = SyncJob(data, tmp_path / "nope").run(Trigger.MANUAL)
    assert result.state == RunState.FAILED
    assert any("is not a folder" in line for line in result.lines)


def test_portal_accounts_are_synced(hera_portal, conn, data, tmp_path):  # noqa: F811 (the fixture)
    """Download the portal's new bills, as `hera portal sync` does."""
    import_by_hand(conn, data, tmp_path)
    standard_portal(hera_portal)
    result = SyncJob(data).run(Trigger.SCHEDULE)
    assert (result.state, result.downloaded) == (RunState.OK, 1)
    assert "portal account default: 4 bill(s) listed, 1 downloaded" in result.lines
    assert hera_portal.downloads() == ["200"]


def test_server_sync_stores_readings_without_failing(hera_portal, conn, data, tmp_path):  # noqa: F811 (the fixture)
    """The daily sync also stores readings; a source that fails is logged, and the run stays OK."""
    import_by_hand(conn, data, tmp_path)
    readings_portal(hera_portal)
    result = SyncJob(data).run(Trigger.SCHEDULE)
    assert result.state == RunState.OK
    assert any(line.startswith("portal account default readings: 3 meter reading(s) (3 new)") for line in result.lines)
    assert "portal account default: could not read the gas readings: archive readings: HTTP 500" in result.lines


def test_a_refused_pdf_does_not_fail_the_run(hera_portal, conn, data, tmp_path, caplog):  # noqa: F811
    """Count a PDF the portal refuses apart from the failures, and keep the run OK."""
    import_by_hand(conn, data, tmp_path)
    standard_portal(hera_portal)
    hera_portal.refused.add("200")
    job = SyncJob(data)
    with caplog.at_level("INFO", logger="hera_analyzer.jobs"):
        result = job.run(Trigger.SCHEDULE)
    assert (result.state, result.downloaded) == (RunState.OK, 0)
    assert "portal account default: 4 bill(s) listed, 0 downloaded, 1 PDF(s) refused by the portal" in result.lines
    progress = job.progress.snapshot()
    assert (progress.downloaded, progress.refused, progress.failed) == (0, 1, 0)
    assert "no PDF for the bill of 2025-05-12, the portal refused it: bill PDF: HTTP 400" in caplog.text
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_portal_run_progress_is_followed_and_logged(hera_portal, conn, data, tmp_path, caplog):  # noqa: F811
    """Count the bills listed, handled and downloaded, and log each step and download."""
    import_by_hand(conn, data, tmp_path)
    standard_portal(hera_portal)
    job = SyncJob(data)
    with caplog.at_level("INFO", logger="hera_analyzer.jobs"):
        job.run(Trigger.MANUAL)

    progress = job.progress.snapshot()
    assert (progress.bills_listed, progress.bills_checked, progress.downloaded, progress.failed) == (4, 4, 1, 0)
    assert progress.size_bytes > 0 and progress.percent == 100
    log = caplog.text
    assert "syncing portal account default (1 of 1)" in log
    assert "4 bill(s) listed" in log
    assert "downloaded the bill of" in log
    assert "portal account default: 4 bill(s) listed, 1 downloaded" in log  # the run's summary too


def test_progress_counts_downloads_size_and_speed():
    """Add up the downloads, tell the failed ones apart, and work out the speed."""
    ticks = iter([0.0, 0.0, 10.0])
    progress = SyncProgress(clock=lambda: next(ticks))
    progress.start(1)
    progress.step("checking the bills")
    progress.bills_listed(4)
    progress.bill_checked()
    progress.bill_downloaded(Download(date(2026, 3, 1), ("ELETTRICITA",), 1, None, 250_000, 0.5))
    progress.bill_downloaded(Download(date(2026, 5, 1), ("GAS",), None, "HTTP 500", None, 0.5))

    snap = progress.snapshot()
    assert (snap.step, snap.bills_listed, snap.bills_checked) == ("checking the bills", 4, 1)
    assert (snap.downloaded, snap.failed, snap.size) == (1, 1, "250.0 KB")
    assert snap.percent == 25 and snap.speed == "250.0 KB/s" and snap.elapsed_s == 10.0


@pytest.mark.parametrize(
    ("size", "text"), [(0, "0 B"), (999, "999 B"), (1500, "1.5 KB"), (2_300_000, "2.3 MB"), (4.2e9, "4.2 GB")]
)
def test_human_size(size, text):
    """Format byte counts for people."""
    assert human_size(size) == text


def test_refused_login_fails_the_run(hera_portal, data):  # noqa: F811 (the fixture)
    """Fail the run, and say which account, when the portal refuses a login."""
    result = SyncJob(data, client_factory=lambda: _refusing_client()).run(Trigger.MANUAL)
    assert result.state == RunState.FAILED
    assert any(line.startswith("portal account default: FAILED login") for line in result.lines)


def _refusing_client():
    """Return a portal client whose login is always refused."""
    from hera_analyzer import portal

    return portal.PortalClient(lambda method, url, headers, body: portal.Response(401, {}, b"{}"))


def test_a_run_while_other_work_holds_the_archive_is_refused(data):
    """Refuse to start a run, or other work, while the archive is held; free it afterwards."""
    job = SyncJob(data)
    with job.exclusive("import"):
        assert job.busy_with == "import" and not job.running
        with pytest.raises(SyncBusyError, match="import is already running"):
            job.run(Trigger.MANUAL)
        with pytest.raises(SyncBusyError, match="import is running"), job.exclusive("reparse"):
            pass
    assert job.busy_with is None


def test_running_is_true_only_during_a_sync_run(data, no_portal):
    """Say a sync is running while its steps run, and not afterwards."""
    job = SyncJob(data)
    seen = []
    job.progress.step = lambda text: seen.append((text, job.running, job.busy_with))
    job.run(Trigger.MANUAL)
    assert seen and all(running and holder == "sync" for _, running, holder in seen)
    assert not job.running and job.busy_with is None


def test_runs_left_running_are_closed(conn):
    """Mark as failed the runs a stopped server left running."""
    store = SyncRunStore(conn)
    store.start(Trigger.SCHEDULE)
    assert store.close_interrupted() == 1
    (run,) = store.recent()
    assert (run["status"], run["message"]) == ("failed", "the server stopped during the run")


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 12, 19, 5, 0), datetime(2026, 12, 19, 6, 30)),
        (datetime(2026, 12, 19, 6, 30), datetime(2026, 12, 20, 6, 30)),
        (datetime(2026, 12, 31, 23, 0), datetime(2027, 1, 1, 6, 30)),
    ],
)
def test_next_run_is_today_or_tomorrow(now, expected):
    """Run later today if the time is still ahead, else tomorrow."""
    assert next_run(now, time(6, 30)) == expected


def test_scheduler_runs_the_job_at_its_time():
    """Run the job with the schedule trigger when its time comes."""
    ran = threading.Event()

    class FakeJob:
        """Records the trigger of each run."""

        def __init__(self):
            """Start with no runs."""
            self.triggers: list[Trigger] = []

        def run(self, trigger):
            """Record the trigger and signal the test."""
            self.triggers.append(trigger)
            ran.set()

    job = FakeJob()
    scheduler = DailyScheduler(job, time(6, 30), now=lambda: datetime(2026, 12, 19, 6, 29, 59, 950_000))
    scheduler.start()
    try:
        assert ran.wait(timeout=5)
    finally:
        scheduler.stop()
    assert job.triggers[0] == Trigger.SCHEDULE
    assert scheduler.next_run.date() == date(2026, 12, 19)
