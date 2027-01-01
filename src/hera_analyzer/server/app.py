"""The web app of `hera serve`: the archive's pages, the "Sync now" button and the other `hera` actions.

No `from __future__ import annotations` here: FastAPI reads the endpoints' annotations at
runtime, and they use a local alias (`Conn`).
"""

import logging
import os
import secrets
import sqlite3
import tempfile
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import ChoiceLoader, Environment, PackageLoader, select_autoescape
from starlette.background import BackgroundTask

from hera_analyzer import PROJECT_URL, __version__
from hera_analyzer.analysis import DailyUsage
from hera_analyzer.config import DataDir
from hera_analyzer.db import Database
from hera_analyzer.export import EXPORTS, SOURCES
from hera_analyzer.jobs import SyncBusyError, SyncJob, SyncRunStore, Trigger
from hera_analyzer.notify import Notification, Notifier, NotifyError, NotifyEvent, NotifyLevel
from hera_analyzer.report import PAGE, PLOTLY, ReportWriter
from hera_analyzer.server.actions import ActionResult, ArchiveActions, Upload
from hera_analyzer.server.agent_prompt import AgentPrompt
from hera_analyzer.server.dashboard import Dashboard
from hera_analyzer.server.scheduler import DailyScheduler

log = logging.getLogger(__name__)

UTILITIES = ("electricity", "gas", "water")
# Hera's own site, linked from every page (marked as external)
HERA_PORTAL_URL = "https://servizionline.gruppohera.it/"
# requests made every few seconds or minutes by the page and the container's health check:
# their access-log lines would hide everything else
QUIET_PATHS = frozenset({"/sync/status", "/healthz"})
# how many sync runs the Schedule page lists
SYNCS_SHOWN = 50
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
}


@dataclass(frozen=True, slots=True)
class ServerConfig:
    """How `hera serve` runs.

    Attributes:
        data: The data folder.
        password: The UI password; None for no password (only allowed on a loopback address).
        sync_at: The local time of the daily sync; None for no schedule.
        inbox: A folder imported at each sync run; None for none.
        notifier: Where to send notifications after each run; None for none.
        notify_on: Which events are notified.
    """

    data: DataDir
    password: str | None = field(default=None, repr=False)
    sync_at: time | None = None
    inbox: Path | None = None
    notifier: Notifier | None = field(default=None, repr=False)
    notify_on: frozenset[NotifyEvent] = frozenset(NotifyEvent)


class PasswordCheck:
    """FastAPI dependency: HTTP basic auth against the UI password (any user name)."""

    def __init__(self, password: str | None) -> None:
        """Check against this password; None lets every request through."""
        self.password = password
        self.basic = HTTPBasic(realm="hera", auto_error=False)

    async def __call__(self, request: Request) -> None:
        """Let the request through, or answer 401.

        Raises:
            HTTPException: 401 when the password is missing or wrong.
        """
        if self.password is None:
            return
        credentials: HTTPBasicCredentials | None = await self.basic(request)
        if credentials is None or not secrets.compare_digest(
            credentials.password.encode("utf-8"), self.password.encode("utf-8")
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="password required",
                headers={"WWW-Authenticate": 'Basic realm="hera"'},
            )


class QuietPolling(logging.Filter):
    """Drop uvicorn's access-log lines of the polling and health-check requests (QUIET_PATHS)."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Keep every line but those of QUIET_PATHS answered with 200.

        uvicorn's access records carry (client, method, path, HTTP version, status) as args.
        """
        args = record.args
        if isinstance(args, tuple) and len(args) == 5:
            path = str(args[2]).split("?", 1)[0]
            return not (path in QUIET_PATHS and args[4] == 200)
        return True


def local_time(stamp: str | None) -> str:
    """Show a time stored in the database (ISO, UTC) in the server's time zone.

    Args:
        stamp: The stored time, e.g. "2026-12-18T23:38:43+00:00", or None.

    Returns:
        The local time to the minute, e.g. "2026-12-19 00:38" in Europe/Rome; "-" for None.
    """
    if not stamp:
        return "-"
    return datetime.fromisoformat(stamp).astimezone().strftime("%Y-%m-%d %H:%M")


def require_same_site(request: Request) -> None:
    """Refuse a state-changing request that may come from another site.

    Browsers resend basic-auth credentials to any page that posts to the server, so a
    POST must carry htmx's HX-Request header (which another site cannot add without a
    CORS preflight this app never answers) and, if the browser sends an Origin, the same
    host as the request.

    Raises:
        HTTPException: 403 when the request may be cross-site.
    """
    if request.headers.get("hx-request") != "true":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="use the button on the page")
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="cross-site request refused")


class HeraServer:
    """Builds the FastAPI app around a sync job and its schedule."""

    def __init__(
        self, config: ServerConfig, job: SyncJob | None = None, scheduler: DailyScheduler | None = None
    ) -> None:
        """Serve this data folder.

        Args:
            config: How to run.
            job: The sync job (default: one on the config's data folder and inbox).
            scheduler: The daily schedule (default: one at config.sync_at, if set).
        """
        self.config = config
        self.job = job or SyncJob(config.data, config.inbox, notifier=config.notifier, notify_on=config.notify_on)
        if scheduler is None and config.sync_at is not None:
            scheduler = DailyScheduler(self.job, config.sync_at)
        self.scheduler = scheduler
        self.actions = ArchiveActions(config.data, self.job)
        env = Environment(
            # the second folder has the report's parts, shared with the standalone report
            loader=ChoiceLoader(
                [PackageLoader("hera_analyzer.server", "templates"), PackageLoader("hera_analyzer", "templates")]
            ),
            autoescape=select_autoescape(default=True),
        )
        env.filters["local_time"] = local_time
        self.templates = Jinja2Templates(env=env)

    @property
    def report_dir(self) -> Path:
        """Return the folder the sync job writes the reports into."""
        return self.config.data.root / "report"

    def db(self) -> Iterator[sqlite3.Connection]:
        """FastAPI dependency: a database connection for one request."""
        conn = Database.open(self.config.data.db_path).conn
        try:
            yield conn
        finally:
            conn.close()

    def startup(self) -> None:
        """Prepare the data folder: close runs a stopped server left open, write the reports."""
        access_log = logging.getLogger("uvicorn.access")
        if not any(isinstance(f, QuietPolling) for f in access_log.filters):
            access_log.addFilter(QuietPolling())
        database = Database.open(self.config.data.db_path)
        try:
            closed = SyncRunStore(database.conn).close_interrupted()
            if closed:
                log.warning("%d sync run(s) were interrupted by a restart", closed)
            DailyUsage(database.conn).rebuild()
            ReportWriter(database.conn).write(self.report_dir)
        finally:
            database.conn.close()
        if self.scheduler is not None:
            self.scheduler.start()

    def shutdown(self) -> None:
        """Stop the schedule."""
        if self.scheduler is not None:
            self.scheduler.stop()

    def app(self) -> FastAPI:
        """Return the FastAPI app."""

        @asynccontextmanager
        async def lifespan(_: FastAPI) -> AsyncIterator[None]:
            self.startup()
            yield
            self.shutdown()

        app = FastAPI(title="hera", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None)
        app.mount(
            "/static",
            StaticFiles(packages=[("hera_analyzer.server", "static"), ("hera_analyzer", "static")]),
            name="static",
        )

        @app.middleware("http")
        async def security_headers(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
            response = await call_next(request)
            for name, value in SECURITY_HEADERS.items():
                response.headers.setdefault(name, value)
            return response

        @app.get("/healthz")
        def healthz() -> dict[str, str]:
            """Answer the container's health check; no password needed."""
            return {"status": "ok", "version": __version__}

        @app.get("/favicon.ico", include_in_schema=False)
        def favicon() -> FileResponse:
            """Serve the icon browsers ask for at this fixed path; no password needed."""
            return FileResponse(Path(__file__).parent / "static" / "favicon-32.png", media_type="image/png")

        self._add_pages(app)
        return app

    def _add_pages(self, app: FastAPI) -> None:
        """Add the password-protected pages and the sync endpoints."""
        auth = [Depends(PasswordCheck(self.config.password))]
        Conn = Annotated[sqlite3.Connection, Depends(self.db)]  # noqa: N806 (a type alias)

        @app.get("/", response_class=HTMLResponse, dependencies=auth)
        def overview(request: Request, conn: Conn) -> Response:
            """Show the last bill of each utility, the checks summary, the supplies and the reports."""
            dashboard = Dashboard(conn)
            return self._page(
                request,
                "overview.j2",
                supplies=dashboard.supplies(),
                counts=dashboard.finding_counts(),
                reports=dashboard.reports(),
                last_bills=dashboard.last_bills(),
                last_sync=dashboard.last_sync(),
                syncing=self.job.running,
            )

        @app.get("/periods", response_class=HTMLResponse, dependencies=auth)
        def periods(
            request: Request,
            conn: Conn,
            utility: Annotated[str | None, Query()] = None,
            supply: Annotated[str | None, Query()] = None,
        ) -> Response:
            """List the billed periods, newest first per supply."""
            utility = utility if utility in UTILITIES else None
            rows = Dashboard(conn).periods(utility, supply or None)
            return self._page(request, "periods.j2", rows=rows, utility=utility, supply=supply or "")

        @app.get("/checks", response_class=HTMLResponse, dependencies=auth)
        def checks(request: Request, conn: Conn) -> Response:
            """List the findings of the last check run."""
            return self._page(request, "checks.j2", findings=Dashboard(conn).findings())

        @app.get("/syncs", response_class=HTMLResponse, dependencies=auth)
        def syncs(request: Request, conn: Conn) -> Response:
            """Explain the schedule, show the sync box and list the latest sync runs."""
            return self._page(
                request,
                "syncs.j2",
                runs=Dashboard(conn).sync_runs(SYNCS_SHOWN),
                sync_at=self.config.sync_at,
                inbox=self.config.inbox,
                **self._sync_state(conn),
            )

        @app.get("/sync/status", response_class=HTMLResponse, dependencies=auth)
        def sync_status(request: Request, conn: Conn) -> Response:
            """Return the sync box; the page polls it while a run is in progress.

            The answer that ends the polling also brings the list of runs up to date.
            """
            return self._sync_box(request, conn)

        @app.post("/sync", response_class=HTMLResponse, dependencies=[*auth, Depends(require_same_site)])
        def sync_now(request: Request, conn: Conn) -> Response:
            """Start a sync run in the background and return the sync box."""
            message = None
            if self.job.busy_with:
                message = f"Wait: {self.job.busy_with} is running."
            else:
                threading.Thread(target=self._run_manual, name="hera-sync-now", daemon=True).start()
            return self._sync_box(request, conn, message=message, starting=message is None)

        self._add_actions(app, auth)

    def _add_actions(self, app: FastAPI, auth: list[Any]) -> None:
        """Add the pages and endpoints of the other `hera` commands: import, reparse, check, fix, reports, export."""
        post = [*auth, Depends(require_same_site)]
        Conn = Annotated[sqlite3.Connection, Depends(self.db)]  # noqa: N806 (a type alias)

        @app.get("/supplies", response_class=HTMLResponse, dependencies=auth)
        def supplies(request: Request, conn: Conn) -> Response:
            """List every supply with its code, and let each be labelled."""
            return self._page(request, "supplies.j2", supplies=Dashboard(conn).supplies())

        @app.post("/supplies/{supply_id}/label", response_class=HTMLResponse, dependencies=post)
        def label(request: Request, supply_id: int, label: Annotated[str, Form()] = "") -> Response:
            """Set or remove a supply's label, like `hera supplies label`."""
            return self._act(request, lambda: self.actions.label(supply_id, label))

        @app.post("/checks/run", response_class=HTMLResponse, dependencies=post)
        def run_checks(request: Request) -> Response:
            """Run the checks, like `hera check`, and show the new findings."""
            return self._act(request, self.actions.check, refresh="_findings.j2")

        @app.post("/checks/fix", response_class=HTMLResponse, dependencies=post)
        def fix_findings(request: Request) -> Response:
            """Repair the simple findings, like `hera check --fix`, and show what is left."""
            return self._act(request, self.actions.fix, refresh="_findings.j2")

        @app.get("/reports", response_class=HTMLResponse, dependencies=auth)
        def reports(request: Request, conn: Conn) -> Response:
            """Show the report, worked out from the database as it is now."""
            writer = ReportWriter(conn)
            found = writer.reports()
            return self._page(
                request,
                "reports.j2",
                data_json=writer.page_data(found) if found else None,
                plotly=PLOTLY,
                download_url="/reports/download",
            )

        @app.get(f"/reports/{PAGE}", dependencies=auth)
        def old_report() -> RedirectResponse:
            """Send bookmarks of the page this address had to the Reports tab (browsers keep the #tab)."""
            return RedirectResponse("/reports")

        @app.get("/reports/download", dependencies=auth)
        def download_report(conn: Conn) -> HTMLResponse:
            """Download the report as one file that works offline, as `hera report` writes it.

            Raises:
                HTTPException: 404 when no supply has billed consumption.
            """
            writer = ReportWriter(conn)
            found = writer.reports()
            if not found:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
            return HTMLResponse(
                writer.standalone(found),
                headers={"Content-Disposition": f'attachment; filename="hera-report-{date.today()}.html"'},
            )

        @app.get("/import", response_class=HTMLResponse, dependencies=auth)
        def import_page(request: Request) -> Response:
            """Show the upload form and the reparse buttons."""
            return self._page(request, "import.j2")

        @app.post("/import", response_class=HTMLResponse, dependencies=post)
        def import_files(request: Request, files: list[UploadFile]) -> Response:
            """Import uploaded PDFs and ZIP files, like `hera import`."""
            uploads = [Upload(f.filename or "upload.pdf", f.file) for f in files if f.filename]
            return self._act(request, lambda: self.actions.import_uploads(uploads))

        @app.post("/reparse", response_class=HTMLResponse, dependencies=post)
        def reparse(request: Request, everything: Annotated[bool, Form()] = False) -> Response:
            """Parse archived PDFs again, like `hera reparse [--all]`."""
            return self._act(request, lambda: self.actions.reparse(everything))

        @app.get("/export", response_class=HTMLResponse, dependencies=auth)
        def export_page(request: Request, conn: Conn) -> Response:
            """List the downloads (each view as CSV, the PDFs as a ZIP) and how other tools can read the data."""
            base_url = str(request.base_url).rstrip("/")
            return self._page(
                request,
                "export.j2",
                exports=sorted(EXPORTS),
                sources=SOURCES,
                db_path=self.config.data.db_path,
                base_url=base_url,
                agent_prompt=AgentPrompt(conn, self.templates.env).text(base_url, self.config.password is not None),
            )

        @app.get("/export/csv/{what}", dependencies=auth)
        def export_csv(what: str) -> Response:
            """Download one view as CSV, like `hera export csv`.

            Raises:
                HTTPException: 404 for an unknown view.
            """
            if what not in EXPORTS:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
            return Response(
                self.actions.csv(what),
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="hera-{what}.csv"'},
            )

        @app.get("/export/pdfs", dependencies=auth)
        def export_pdfs(source: Annotated[str, Query()] = "all") -> FileResponse:
            """Download the archived PDFs as a ZIP, with the names `hera export pdfs` gives them.

            Raises:
                HTTPException: 404 for an unknown source.
            """
            if source not in SOURCES:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
            handle, name = tempfile.mkstemp(prefix="hera-pdfs-", suffix=".zip")
            os.close(handle)
            path = Path(name)
            try:
                self.actions.pdf_zip(path, source)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
            return FileResponse(
                path,
                media_type="application/zip",
                filename=f"hera-bills-{source}.zip",
                background=BackgroundTask(path.unlink, missing_ok=True),
            )

        @app.post("/notify/test", response_class=HTMLResponse, dependencies=post)
        def notify_test(request: Request) -> Response:
            """Send a test notification, like `hera notify-test`."""
            return self._act(request, self._notify_test)

    def _notify_test(self) -> ActionResult:
        """Send a test notification to the configured targets."""
        if self.config.notifier is None:
            return ActionResult("Notifications are off: set HERA_NOTIFY_FILE or HERA_NOTIFY.", ok=False)
        body = "If you can read this, hera's notifications work (sent from the web UI)."
        try:
            self.config.notifier.send(
                Notification(NotifyEvent.BILLS, "hera: test notification", body, NotifyLevel.INFO)
            )
        except NotifyError as exc:
            return ActionResult(f"Test notification not sent: {exc}", ok=False)
        return ActionResult("Test notification sent.")

    def _act(self, request: Request, action: Callable[[], ActionResult], refresh: str | None = None) -> Response:
        """Run an action and render its result, plus the part of the page it changed.

        Args:
            request: The request.
            action: The action; a running sync or action makes it wait for its turn.
            refresh: A partial template to re-render in the page (htmx out-of-band swap).
        """
        try:
            result = action()
        except SyncBusyError as exc:
            result = ActionResult(f"Not now: {exc}.", ok=False)
        context: dict[str, Any] = {"result": result, "refresh": refresh}
        if refresh:
            database = Database.open(self.config.data.db_path)
            try:
                dashboard = Dashboard(database.conn)
                context.update(findings=dashboard.findings(), oob=True)
            finally:
                database.conn.close()
        return self.templates.TemplateResponse(request, "_action_result.j2", context)

    def _run_manual(self) -> None:
        """Run the job for the "Sync now" button, in its own thread."""
        try:
            self.job.run(Trigger.MANUAL)
        except SyncBusyError:
            log.info("manual sync skipped: another one is running")
        except Exception:  # the thread must not die silently
            log.exception("manual sync failed")

    def _sync_box(
        self, request: Request, conn: sqlite3.Connection, message: str | None = None, starting: bool = False
    ) -> Response:
        """Render the sync box alone; once no run is in progress, with the list of runs for the page to swap in."""
        state = self._sync_state(conn, message, starting)
        if not state["running"]:
            state.update(runs=Dashboard(conn).sync_runs(SYNCS_SHOWN), oob=True)
        return self.templates.TemplateResponse(request, "_sync_box.j2", state)

    def _sync_state(
        self, conn: sqlite3.Connection, message: str | None = None, starting: bool = False
    ) -> dict[str, Any]:
        """Return what the sync box shows: state, last run, next scheduled run, notifications.

        Args:
            conn: The database connection.
            message: A note on the last press of the button, if any.
            starting: Whether the button has just started a run.
        """
        runs = SyncRunStore(conn).recent(1)
        running = self.job.running
        return {
            "running": starting or running,
            # right after the button the run may not have started: its progress would be the last run's
            "progress": self.job.progress.snapshot() if running and not starting else None,
            "last": runs[0] if runs else None,
            "next_run": self.scheduler.next_run if self.scheduler else None,
            "message": message,
            "notify_on": sorted(self.config.notify_on) if self.config.notifier else None,
        }

    def _page(self, request: Request, template: str, **context: Any) -> Response:
        """Render a full page."""
        return self.templates.TemplateResponse(
            request,
            template,
            {"version": __version__, "project_url": PROJECT_URL, "hera_portal_url": HERA_PORTAL_URL, **context},
        )
