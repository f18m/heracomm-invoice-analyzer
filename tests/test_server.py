"""The web UI of `hera serve`, through FastAPI's test client. All data is made up."""

import time as clock
from datetime import time

import pytest
from fastapi.testclient import TestClient

from conftest import legacy_bill, make_pdf
from hera_analyzer.cli import main
from hera_analyzer.cli.server_commands import is_loopback, ui_password
from hera_analyzer.jobs import SyncRunStore
from hera_analyzer.server.app import HeraServer, ServerConfig, local_time

PASSWORD = "made-up-ui-password"
AUTH = ("anyone", PASSWORD)
HTMX = {"HX-Request": "true"}


@pytest.fixture
def inbox(tmp_path, monkeypatch):
    """Return an inbox folder with one bill; the portal is not set up."""
    for name in ("HERA_EMAIL", "HERA_PASSWORD", "HERA_PASSWORD_FILE"):
        monkeypatch.delenv(name, raising=False)
    make_pdf(tmp_path / "inbox" / "a.pdf", [legacy_bill()])
    return tmp_path / "inbox"


@pytest.fixture
def server(data, inbox):
    """Return a server with a password, an inbox and a daily schedule."""
    return HeraServer(ServerConfig(data, PASSWORD, time(6, 30), inbox))


@pytest.fixture
def client(server):
    """Yield a test client of the server, its startup and shutdown included."""
    with TestClient(server.app()) as test_client:
        yield test_client


def wait_for_sync(server):
    """Wait until the background sync run is over."""
    deadline = clock.monotonic() + 10
    while server.job.running and clock.monotonic() < deadline:
        clock.sleep(0.05)
    assert not server.job.running


def test_health_check_needs_no_password(client):
    """Answer the container's health check without a password."""
    response = client.get("/healthz")
    assert response.status_code == 200 and response.json()["status"] == "ok"


@pytest.mark.parametrize("path", ["/", "/periods", "/checks", "/syncs", "/sync/status"])
def test_pages_need_the_password(client, path):
    """Ask for the password on every page, and refuse a wrong one."""
    assert client.get(path).status_code == 401
    assert client.get(path).headers["www-authenticate"].startswith("Basic")
    assert client.get(path, auth=("anyone", "wrong")).status_code == 401
    assert client.get(path, auth=AUTH).status_code == 200


def test_sync_now_imports_the_inbox_and_shows_the_result(server, client, conn):
    """Run a sync in the background from the button, then show its result."""
    response = client.post("/sync", auth=AUTH, headers=HTMX)
    assert response.status_code == 200 and "running" in response.text
    wait_for_sync(server)

    (run,) = SyncRunStore(conn).recent()
    assert (run["trigger"], run["status"], run["inbox_imported"]) == ("manual", "ok", 1)
    box = client.get("/sync/status", auth=AUTH).text
    assert "1 from the inbox" in box and "Next scheduled run:" in box
    assert "IT001E00000001" in client.get("/", auth=AUTH).text
    assert "2025-01-01" in client.get("/periods", auth=AUTH).text


def test_sync_now_refuses_cross_site_requests(client):
    """Refuse a sync request without htmx's header, or from another origin."""
    assert client.post("/sync", auth=AUTH).status_code == 403
    evil = {**HTMX, "Origin": "http://evil.example"}
    assert client.post("/sync", auth=AUTH, headers=evil).status_code == 403


def test_report_pages_are_served_and_nothing_else(server, client):
    """Serve the report pages the sync wrote, and refuse other paths."""
    client.post("/sync", auth=AUTH, headers=HTMX)
    wait_for_sync(server)
    overview = client.get("/", auth=AUTH).text
    assert "/reports/electricity_IT001E00000001/consumi_settimanali.html" in overview
    page = client.get("/reports/electricity_IT001E00000001/consumi_settimanali.html", auth=AUTH)
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert client.get("/reports/electricity_IT001E00000001/other.html", auth=AUTH).status_code == 404
    assert client.get("/reports/..%2F..%2Fhera.db/consumi_settimanali.html", auth=AUTH).status_code == 404


def test_labels_are_escaped(server, client, conn):
    """Escape what users typed, such as a supply label, in the pages."""
    client.post("/sync", auth=AUTH, headers=HTMX)
    wait_for_sync(server)
    with conn:
        conn.execute("UPDATE supplies SET label = '<script>alert(1)</script>'")
    text = client.get("/", auth=AUTH).text
    assert "<script>alert(1)</script>" not in text and "&lt;script&gt;" in text


def test_run_times_are_shown_in_local_time(monkeypatch):
    """Show the stored UTC times in the server's time zone (TZ), to the minute."""
    monkeypatch.setenv("TZ", "Europe/Rome")
    clock.tzset()
    try:
        assert local_time("2026-12-18T23:38:43+00:00") == "2026-12-19 00:38"
        assert local_time("2026-07-01T10:00:00+00:00") == "2026-07-01 12:00"
        assert local_time(None) == "-"
    finally:
        monkeypatch.undo()
        clock.tzset()


def test_notification_status_is_shown(data, inbox):
    """Say in the sync box whether notifications are on, and for what."""
    from hera_analyzer.notify import NotifyEvent

    class Silent:
        """A notifier that sends nothing."""

        def send(self, notification):
            """Drop the notification."""

    on = ServerConfig(data, None, None, inbox, Silent(), frozenset({NotifyEvent.FAILURE, NotifyEvent.ERRORS}))
    with TestClient(HeraServer(on).app()) as client:
        assert "Notifications: on errors, failure." in client.get("/sync/status").text
    with TestClient(HeraServer(ServerConfig(data, None, None, inbox)).app()) as client:
        assert "Notifications: off" in client.get("/sync/status").text


def test_security_headers(client):
    """Send headers that keep the pages out of frames and stop content sniffing."""
    headers = client.get("/healthz").headers
    assert headers["x-frame-options"] == "DENY" and headers["x-content-type-options"] == "nosniff"


def test_without_password_the_pages_are_open(data, inbox):
    """Serve the pages without a password when none is set (only allowed on loopback)."""
    with TestClient(HeraServer(ServerConfig(data, None, None, inbox)).app()) as client:
        assert client.get("/").status_code == 200
        assert "No daily schedule" in client.get("/sync/status").text


def test_serve_refuses_a_network_address_without_password(monkeypatch, data, capsys):
    """Refuse to listen beyond this machine without a UI password."""
    for name in ("HERA_UI_PASSWORD", "HERA_UI_PASSWORD_FILE"):
        monkeypatch.delenv(name, raising=False)
    assert main(["--data-dir", str(data.root), "serve", "--host", "0.0.0.0"]) == 2
    assert "needs a UI password" in capsys.readouterr().err


def test_ui_password_from_file_or_environment(tmp_path):
    """Read the UI password from a file first, else from the environment."""
    secret = tmp_path / "pw"
    secret.write_text(PASSWORD + "\n")
    assert ui_password({"HERA_UI_PASSWORD_FILE": str(secret), "HERA_UI_PASSWORD": "x"}) == PASSWORD
    assert ui_password({"HERA_UI_PASSWORD": "x"}) == "x"
    assert ui_password({}) is None
    secret.write_text("\n")
    with pytest.raises(ValueError, match="empty"):
        ui_password({"HERA_UI_PASSWORD_FILE": str(secret)})


@pytest.mark.parametrize(
    ("host", "loopback"), [("127.0.0.1", True), ("localhost", True), ("::1", True), ("0.0.0.0", False), ("nas", False)]
)
def test_loopback_addresses(host, loopback):
    """Tell the addresses that only this machine can reach."""
    assert is_loopback(host) is loopback


def test_sync_box_shows_the_progress_of_a_running_sync(data, inbox):
    """Show the step, the bills checked, and the downloads' count, size and speed while a sync runs."""
    from datetime import date

    from hera_analyzer.jobs import SyncJob, SyncProgress
    from hera_analyzer.sync import Download

    class RunningJob(SyncJob):
        """A sync job that is always in the middle of a run."""

        @property
        def running(self):
            """Pretend a run is in progress."""
            return True

    job = RunningJob(data, inbox)
    job.progress = SyncProgress()
    job.progress.start(7)
    job.progress.step("portal account casa (1 of 1): signing in, then checking the bills")
    job.progress.bills_listed(8)
    for _ in range(2):
        job.progress.bill_checked()
    job.progress.bill_downloaded(Download(date(2026, 3, 1), ("ELETTRICITA",), 1, None, 300_000, 1.0))

    with TestClient(HeraServer(ServerConfig(data, None, None, inbox), job=job).app()) as client:
        box = client.get("/sync/status").text
    assert "portal account casa (1 of 1): signing in, then checking the bills" in box
    assert '<progress value="2" max="8">' in box and "2 of 8 bill(s) checked" in box
    assert "1 downloaded (300.0 KB, 300.0 KB/s)" in box
    assert 'hx-trigger="every 2s"' in box


def test_polling_requests_stay_out_of_the_access_log():
    """Drop the access-log lines of the status polling and the health check, keep the others."""
    import logging

    from hera_analyzer.server.app import QuietPolling

    def record(path, status):
        """Make an access-log record as uvicorn does."""
        args = ("192.0.2.1:5000", "GET", path, "1.1", status)
        return logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', args, None)

    quiet = QuietPolling()
    assert not quiet.filter(record("/sync/status", 200))
    assert not quiet.filter(record("/healthz", 200))
    assert quiet.filter(record("/sync/status", 401))
    assert quiet.filter(record("/", 200))
    assert quiet.filter(logging.LogRecord("hera", logging.INFO, "", 0, "plain message", None, None))
