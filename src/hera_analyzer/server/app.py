"""The web app of `hera serve`: a few read-only pages and a "Sync now" button.

No `from __future__ import annotations` here: FastAPI reads the endpoints' annotations at
runtime, and they use a local alias (`Conn`).
"""

import logging
import re
import secrets
import sqlite3
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, time
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, PackageLoader, select_autoescape

from hera_analyzer import __version__
from hera_analyzer.analysis import DailyUsage
from hera_analyzer.config import DataDir
from hera_analyzer.db import Database
from hera_analyzer.jobs import SyncBusyError, SyncJob, SyncRunStore, Trigger
from hera_analyzer.notify import Notifier, NotifyEvent
from hera_analyzer.report import WEEKLY_PAGE, YEARLY_PAGE, ReportWriter
from hera_analyzer.server.dashboard import Dashboard
from hera_analyzer.server.scheduler import DailyScheduler

log = logging.getLogger(__name__)

UTILITIES = ("electricity", "gas", "water")
FOLDER_RE = re.compile(r"^[A-Za-z0-9_-]+$")
# requests made every few seconds or minutes by the page and the container's health check:
# their access-log lines would hide everything else
QUIET_PATHS = frozenset({"/sync/status", "/healthz"})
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
        env = Environment(
            loader=PackageLoader("hera_analyzer.server", "templates"), autoescape=select_autoescape(default=True)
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
        app.mount("/static", StaticFiles(packages=[("hera_analyzer.server", "static")]), name="static")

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

        self._add_pages(app)
        return app

    def _add_pages(self, app: FastAPI) -> None:
        """Add the password-protected pages and the sync endpoints."""
        auth = [Depends(PasswordCheck(self.config.password))]
        Conn = Annotated[sqlite3.Connection, Depends(self.db)]  # noqa: N806 (a type alias)

        @app.get("/", response_class=HTMLResponse, dependencies=auth)
        def overview(request: Request, conn: Conn) -> Response:
            """Show the supplies, the checks summary, the reports and the last sync runs."""
            dashboard = Dashboard(conn, self.report_dir)
            return self._page(
                request,
                "overview.j2",
                supplies=dashboard.supplies(),
                counts=dashboard.finding_counts(),
                reports=dashboard.reports(),
                runs=dashboard.sync_runs(5),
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
            rows = Dashboard(conn, self.report_dir).periods(utility, supply or None)
            return self._page(request, "periods.j2", rows=rows, utility=utility, supply=supply or "")

        @app.get("/checks", response_class=HTMLResponse, dependencies=auth)
        def checks(request: Request, conn: Conn) -> Response:
            """List the findings of the last check run."""
            return self._page(request, "checks.j2", findings=Dashboard(conn, self.report_dir).findings())

        @app.get("/syncs", response_class=HTMLResponse, dependencies=auth)
        def syncs(request: Request, conn: Conn) -> Response:
            """List the latest sync runs."""
            return self._page(request, "syncs.j2", runs=Dashboard(conn, self.report_dir).sync_runs(50))

        @app.get("/sync/status", response_class=HTMLResponse, dependencies=auth)
        def sync_status(request: Request, conn: Conn) -> Response:
            """Return the sync box; the page polls it while a run is in progress."""
            return self._sync_box(request, conn)

        @app.post("/sync", response_class=HTMLResponse, dependencies=[*auth, Depends(require_same_site)])
        def sync_now(request: Request, conn: Conn) -> Response:
            """Start a sync run in the background and return the sync box."""
            message = None
            if self.job.running:
                message = "A sync is already running."
            else:
                threading.Thread(target=self._run_manual, name="hera-sync-now", daemon=True).start()
            return self._sync_box(request, conn, message=message, starting=message is None)

        @app.get("/reports/{folder}/{page}", dependencies=auth)
        def report(folder: str, page: str) -> FileResponse:
            """Serve one report page written by the sync job.

            Raises:
                HTTPException: 404 for anything but an existing report page.
            """
            path = self.report_dir / folder / page
            if page not in (WEEKLY_PAGE, YEARLY_PAGE) or not FOLDER_RE.match(folder) or not path.is_file():
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
            return FileResponse(path, media_type="text/html")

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
        """Render the sync box: state, last run, next scheduled run, and the button."""
        runs = SyncRunStore(conn).recent(1)
        running = self.job.running
        return self.templates.TemplateResponse(
            request,
            "_sync_box.j2",
            {
                "running": starting or running,
                # right after the button the run may not have started: its progress would be the last run's
                "progress": self.job.progress.snapshot() if running and not starting else None,
                "last": runs[0] if runs else None,
                "next_run": self.scheduler.next_run if self.scheduler else None,
                "message": message,
                "notify_on": sorted(self.config.notify_on) if self.config.notifier else None,
            },
        )

    def _page(self, request: Request, template: str, **context: Any) -> Response:
        """Render a full page."""
        return self.templates.TemplateResponse(request, template, {"version": __version__, **context})
