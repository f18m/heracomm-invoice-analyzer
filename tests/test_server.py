"""The web UI of `hera serve`, through FastAPI's test client. All data is made up."""

import re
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


def test_report_page_is_served_and_nothing_else(server, client):
    """Serve the report page the sync wrote, link each supply's tab, and refuse other paths."""
    assert client.get("/reports/index.html", auth=AUTH).status_code == 404  # not written yet
    client.post("/sync", auth=AUTH, headers=HTMX)
    wait_for_sync(server)
    overview = client.get("/", auth=AUTH).text
    assert re.search(r'href="/reports/index.html#electricity-\d+">Electricity IT001E00000001<', overview)
    page = client.get("/reports/index.html", auth=AUTH)
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert client.get("/reports/index.html").status_code == 401
    assert client.get("/reports/other.html", auth=AUTH).status_code in (404, 405)
    assert client.get("/reports/electricity_IT001E00000001/consumi_settimanali.html", auth=AUTH).status_code == 404
    assert client.get("/reports/..%2Fhera.db", auth=AUTH).status_code in (404, 405)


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
    job.progress.step("syncing portal account casa (1 of 1)")
    job.progress.bills_listed(8)
    for _ in range(2):
        job.progress.bill_checked()
    job.progress.bill_downloaded(Download(date(2026, 3, 1), ("ELETTRICITA",), 1, None, 300_000, 1.0))

    with TestClient(HeraServer(ServerConfig(data, None, None, inbox), job=job).app()) as client:
        box = client.get("/sync/status").text
    assert "syncing portal account casa (1 of 1)" in box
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


# ---- the other hera actions in the web UI (import, reparse, check, report, label, export) ----

ACTIONS = ["/checks/run", "/reports/write", "/reparse", "/supplies/1/label", "/notify/test"]


def bill_pdf(tmp_path, name="upload.pdf", **kwargs):
    """Return the bytes of a made-up one-bill PDF."""
    path = tmp_path / "uploads" / name
    make_pdf(path, [legacy_bill(**kwargs)])
    return path.read_bytes()


def upload(client, files):
    """Post files to the import form, as htmx does."""
    return client.post("/import", auth=AUTH, headers=HTMX, files=[("files", f) for f in files])


@pytest.mark.parametrize("path", ["/supplies", "/reports", "/import", "/export", "/export/csv/periods", "/export/pdfs"])
def test_action_pages_need_the_password(client, path):
    """Ask for the password on the new pages and downloads too."""
    assert client.get(path).status_code == 401
    assert client.get(path, auth=AUTH).status_code == 200


@pytest.mark.parametrize("path", [*ACTIONS, "/import"])
def test_actions_need_the_password_and_refuse_cross_site_requests(client, path):
    """Refuse an action without the password, without htmx's header, or from another origin."""
    assert client.post(path, headers=HTMX).status_code == 401
    assert client.post(path, auth=AUTH).status_code == 403
    assert client.post(path, auth=AUTH, headers={**HTMX, "Origin": "http://evil.example"}).status_code == 403


def test_header_title_icon_and_external_link(client):
    """Show the app's name and icon, and mark the link to Hera's site as external."""
    page = client.get("/", auth=AUTH).text
    assert "HERA Invoice Analyzer</a>" in page and "<title>Overview · HERA Invoice Analyzer</title>" in page
    assert 'href="/static/favicon.svg"' in page
    link = '<a class="external" href="https://servizionline.gruppohera.it/" target="_blank" rel="noopener noreferrer"'
    assert link in page
    assert "(external website)" in page
    icon = client.get("/favicon.ico")  # browsers ask without credentials
    assert icon.status_code == 200 and icon.headers["content-type"] == "image/png"
    assert icon.content.startswith(b"\x89PNG")
    assert client.get("/static/favicon.svg").status_code == 200


def test_upload_imports_pdfs_and_skips_other_files(client, conn, tmp_path):
    """Import uploaded PDFs, skip other files and already imported bills, and refresh the data."""
    pdf = bill_pdf(tmp_path)
    first = upload(client, [("bill.pdf", pdf), ("notes.txt", b"not a bill")])
    assert first.status_code == 200
    assert "Imported 1 new PDF(s), skipped 0 already imported." in first.text
    assert "skipped notes.txt: not a PDF or ZIP file" in first.text
    assert "checks: " in first.text
    assert "2025-01-01" in client.get("/periods", auth=AUTH).text
    assert conn.execute("SELECT COUNT(*) FROM daily_usage").fetchone()[0] > 0

    again = upload(client, [("same-bill.pdf", pdf)])
    assert "Imported 0 new PDF(s), skipped 1 already imported." in again.text


def test_upload_names_cannot_leave_the_upload_folder(client, conn, tmp_path):
    """Keep only the last part of an uploaded file's name."""
    response = upload(client, [("../../outside.pdf", bill_pdf(tmp_path))])
    assert "Imported 1 new PDF(s)" in response.text
    assert conn.execute("SELECT original_name FROM documents").fetchone()[0] == "outside.pdf"
    assert not (tmp_path.parent / "outside.pdf").exists()


def test_upload_without_a_pdf_says_so(client):
    """Say so when no PDF or ZIP was sent."""
    response = upload(client, [("photo.jpg", b"\xff\xd8")])
    assert "Nothing to import: choose PDF or ZIP files." in response.text and "failed" in response.text


def test_reparse_checks_and_reports_from_the_ui(client, tmp_path):
    """Parse again, run the checks and write the reports from their buttons."""
    upload(client, [("bill.pdf", bill_pdf(tmp_path))])
    assert (
        "Parsed 1 document(s) again."
        in client.post("/reparse", auth=AUTH, headers=HTMX, data={"everything": "true"}).text
    )

    checks = client.post("/checks/run", auth=AUTH, headers=HTMX).text
    assert "Checks run." in checks and "checks: 0 error(s)" in checks
    assert '<div id="findings" hx-swap-oob="true">' in checks

    reports = client.post("/reports/write", auth=AUTH, headers=HTMX).text
    assert "Wrote the report: index.html." in reports and '<div id="report-list" hx-swap-oob="true">' in reports
    assert "/reports/index.html#electricity-" in reports
    assert "Open the report" in client.get("/reports", auth=AUTH).text


def test_supply_labels_are_set_and_removed(client, conn, tmp_path):
    """Label a supply from the Supplies page, and remove the label."""
    upload(client, [("bill.pdf", bill_pdf(tmp_path))])
    (supply_id,) = conn.execute("SELECT id FROM supplies").fetchone()
    assert "IT001E00000001" in client.get("/supplies", auth=AUTH).text

    response = client.post(f"/supplies/{supply_id}/label", auth=AUTH, headers=HTMX, data={"label": " Casa "})
    assert "Label set to &#39;Casa&#39;." in response.text
    assert conn.execute("SELECT label FROM supplies").fetchone()[0] == "Casa"
    assert ">Electricity Casa</a>" in client.get("/reports", auth=AUTH).text  # the report shows the new label

    client.post(f"/supplies/{supply_id}/label", auth=AUTH, headers=HTMX, data={"label": ""})
    assert conn.execute("SELECT label FROM supplies").fetchone()[0] is None
    assert "No such supply." in client.post("/supplies/999/label", auth=AUTH, headers=HTMX, data={"label": "x"}).text


def test_actions_wait_for_a_running_sync(server, client):
    """Refuse an action, and the sync button, while other work holds the archive."""
    with server.job.exclusive("import"):
        assert "Not now: import is running" in client.post("/checks/run", auth=AUTH, headers=HTMX).text
        assert "Wait: import is running." in client.post("/sync", auth=AUTH, headers=HTMX).text
    assert "Checks run." in client.post("/checks/run", auth=AUTH, headers=HTMX).text


@pytest.mark.parametrize(
    ("path", "tab"),
    [
        ("/", "Overview"),
        ("/periods", "Periods"),
        ("/reports", "Reports"),
        ("/export", "Export"),
        ("/syncs", "Sync runs"),
    ],
)
def test_the_current_tab_is_marked(client, path, tab):
    """Mark the tab of the page shown, and only that one."""
    page = client.get(path, auth=AUTH).text
    assert f'<a href="{path}" aria-current="page">{tab}</a>' in page
    assert page.count('aria-current="page"') == 1


def test_overview_says_what_the_program_does(client):
    """Describe the program at the top of the overview."""
    page = client.get("/", auth=AUTH).text
    assert "<h2>What this does</h2>" in page
    assert page.index("What this does") < page.index("<h2>Checks</h2>")


def test_reports_page_puts_the_rewrite_button_last_and_says_it_is_rarely_needed(client):
    """Show the report first; the button comes after it, with the note that the report updates by itself."""
    page = client.get("/reports", auth=AUTH).text
    assert page.index("<h2>Report</h2>") < page.index('hx-post="/reports/write"')
    assert "Normally not needed" in page


def test_export_page_explains_how_to_connect_grafana(client, data):
    """Tell how to point a Grafana at the database, with the database's path."""
    page = client.get("/export", auth=AUTH).text
    assert "<h2>Grafana</h2>" in page and "frser-sqlite-datasource" in page
    assert f"<code>{data.db_path}</code>" in page


def test_csv_export_downloads(client, tmp_path):
    """Download each view as CSV, and nothing else."""
    upload(client, [("bill.pdf", bill_pdf(tmp_path))])
    response = client.get("/export/csv/periods", auth=AUTH)
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/csv")
    assert response.headers["content-disposition"] == 'attachment; filename="hera-periods.csv"'
    assert response.text.splitlines()[0].startswith("period_id,") and "2025-01-01" in response.text
    assert client.get("/export/csv/documents", auth=AUTH).status_code == 404
    assert "/export/csv/weekly" in client.get("/export", auth=AUTH).text


def test_pdf_export_is_a_zip_of_the_archived_bills(client, tmp_path):
    """Download the archived PDFs as a ZIP, with readable names."""
    import io
    import zipfile

    upload(client, [("scan0001.pdf", bill_pdf(tmp_path))])
    response = client.get("/export/pdfs", auth=AUTH)
    assert response.status_code == 200 and response.headers["content-type"] == "application/zip"
    assert 'filename="hera-bills-all.zip"' in response.headers["content-disposition"]
    names = zipfile.ZipFile(io.BytesIO(response.content)).namelist()
    assert len(names) == 1 and names[0].endswith("_electricity.pdf")
    empty = zipfile.ZipFile(io.BytesIO(client.get("/export/pdfs?source=portal", auth=AUTH).content))
    assert empty.namelist() == []
    assert client.get("/export/pdfs?source=elsewhere", auth=AUTH).status_code == 404


def test_test_notification_from_the_ui(data, inbox):
    """Send a test notification from the sync box, and say when it fails."""
    from hera_analyzer.notify import NotifyError

    class Recorder:
        """A notifier that keeps what it is sent, or refuses it."""

        def __init__(self, refuse=False):
            """Start empty."""
            self.sent, self.refuse = [], refuse

        def send(self, notification):
            """Keep the notification, or refuse it."""
            if self.refuse:
                raise NotifyError("a notification target refused the message or could not be reached")
            self.sent.append(notification)

    recorder = Recorder()
    with TestClient(HeraServer(ServerConfig(data, None, None, inbox, recorder)).app()) as client:
        assert "Send a test notification" in client.get("/sync/status").text
        assert "Test notification sent." in client.post("/notify/test", headers=HTMX).text
    assert [n.title for n in recorder.sent] == ["hera: test notification"]
    with TestClient(HeraServer(ServerConfig(data, None, None, inbox, Recorder(refuse=True))).app()) as client:
        assert "Test notification not sent:" in client.post("/notify/test", headers=HTMX).text
    with TestClient(HeraServer(ServerConfig(data, None, None, inbox)).app()) as client:
        assert "Send a test notification" not in client.get("/sync/status").text
        assert "Notifications are off" in client.post("/notify/test", headers=HTMX).text


def test_ui_auth_can_be_turned_off_for_a_reverse_proxy(monkeypatch, data, capsys):
    """Serve on a network address without a password when HERA_UI_AUTH=off, and refuse bad values."""
    import uvicorn

    from hera_analyzer.cli.server_commands import ui_auth_off

    served = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: served.update(app=app, **kwargs))
    monkeypatch.setenv("HERA_UI_PASSWORD", PASSWORD)
    monkeypatch.setenv("HERA_UI_AUTH", "off")
    assert main(["--data-dir", str(data.root), "serve", "--host", "0.0.0.0"]) == 0
    assert served["host"] == "0.0.0.0"
    with TestClient(served["app"]) as client:
        assert client.get("/").status_code == 200  # the password is ignored

    monkeypatch.setenv("HERA_UI_AUTH", "maybe")
    assert main(["--data-dir", str(data.root), "serve"]) == 2
    assert "HERA_UI_AUTH must be 'password' or 'off'" in capsys.readouterr().err
    assert ui_auth_off({}) is False and ui_auth_off({"HERA_UI_AUTH": "Password"}) is False


def test_the_shell_hera_variables_do_not_reach_the_tests():
    """See no HERA_* variable of the shell running pytest (conftest.no_hera_environment)."""
    import os

    assert not [name for name in os.environ if name.startswith("HERA_")]
