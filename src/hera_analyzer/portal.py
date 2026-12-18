"""Client for Hera's "Servizi Online" portal (servizionlineb2c.gruppohera.it).

The portal is a web app over a JSON API at myhera.gruppohera.it/api/, the same API the
MyHera mobile app uses. Signing in is a single POST of e-mail and password that returns a
bearer token; the bill list and the bill PDFs are plain authenticated GETs. Nothing here
writes to the account.

The endpoints and headers below are those the portal's own JavaScript uses; Hera does not
document them, so they may change without notice. `hera portal login-check` exercises
them and says which step fails.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Callable, Protocol

from hera_analyzer import __version__

API_BASE = "https://myhera.gruppohera.it/api/"
PORTAL_ORIGIN = "https://servizionlineb2c.gruppohera.it"
TIMEOUT_S = 30

# The headers the portal's web app sends with every API call.
HEADERS = {
    "Accept": "application/json",
    "X-Bwb-Referer": "HERA",
    "X-Bwb-PlatformId": "web",
    "X-App-Platform": "web",
    "X-App-Version": "production",
    "Origin": PORTAL_ORIGIN,
    "Referer": PORTAL_ORIGIN + "/",
    "User-Agent": f"Mozilla/5.0 (compatible; heracomm-invoice-analyzer/{__version__})",
}


@dataclass
class Response:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self):
        return json.loads(self.body.decode("utf-8")) if self.body else None


class Transport(Protocol):
    def __call__(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> Response: ...


def urllib_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> Response:
    """HTTP through the standard library. HTTP error statuses are returned, not raised."""
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as reply:
            return Response(reply.status, {k.lower(): v for k, v in reply.headers.items()}, reply.read())
    except urllib.error.HTTPError as exc:
        return Response(exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read())


class PortalError(Exception):
    """The portal could not be reached or answered something unexpected."""

    def __init__(self, step: str, message: str, status: int | None = None):
        super().__init__(f"{step}: {message}")
        self.step = step
        self.status = status


class LoginRejected(PortalError):
    """The portal refused the credentials, or the account needs action on the website."""


# What a 401 on login means, from the `user_status` the portal returns with it.
LOGIN_401_STATUS = {
    "WAITING_CONFIRMED": "the registration is not confirmed yet: follow the link in Hera's e-mail",
    "USERNAME_CHANGE_PENDING": "an e-mail change is pending: confirm it from Hera's e-mail",
}


@dataclass(frozen=True)
class Credentials:
    email: str
    password: str = field(repr=False)


def credentials_from_env(
    environ: dict[str, str] | None = None,
    prompt: Callable[[str], str] | None = None,
    prompt_secret: Callable[[str], str] | None = None,
) -> Credentials:
    """HERA_EMAIL, and HERA_PASSWORD or HERA_PASSWORD_FILE (a file holding the password,
    e.g. a Docker secret). Missing values are asked for when prompt functions are given."""
    env = os.environ if environ is None else environ
    email = env.get("HERA_EMAIL", "").strip()
    password = env.get("HERA_PASSWORD", "")
    password_file = env.get("HERA_PASSWORD_FILE")
    if not password and password_file:
        with open(password_file, encoding="utf-8") as fh:
            password = fh.read().rstrip("\r\n")
    if not email and prompt:
        email = prompt("Hera e-mail: ").strip()
    if not password and prompt_secret:
        password = prompt_secret("Hera password: ")
    if not email or not password:
        raise ValueError("set HERA_EMAIL and HERA_PASSWORD (or HERA_PASSWORD_FILE)")
    return Credentials(email, password)


@dataclass(frozen=True)
class Bill:
    """One entry of the portal's bill list. `raw` is the portal's own record."""
    ids: str            # billIdRefs: what the PDF download takes
    issued: date | None
    amount: float | None
    services: tuple[str, ...]
    raw: dict

    @classmethod
    def from_api(cls, item: dict) -> "Bill":
        services = tuple(sorted({s.get("type", "") for s in item.get("companyServices") or [] if s.get("type")}))
        amount = item.get("amount")
        return cls(
            ids=str(item.get("billIdRefs") or item.get("id") or ""),
            issued=_to_date(item.get("emissionDate")),
            amount=float(amount) if isinstance(amount, (int, float)) else None,
            services=services,
            raw=item,
        )


def _to_date(value) -> date | None:
    """The portal's dates are epoch milliseconds or ISO strings."""
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
            return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc).date()
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except (ValueError, OverflowError, OSError):
        return None


class PortalClient:
    def __init__(self, transport: Transport | None = None, api_base: str = API_BASE):
        self.transport = transport or urllib_transport
        self.api_base = api_base
        self.access_token: str | None = None
        self.expires_in: int | None = None

    def _call(self, step: str, method: str, path: str, *, json_body=None, params=None, accept=None) -> Response:
        url = urllib.parse.urljoin(self.api_base, path)
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        headers = dict(HEADERS)
        if accept:
            headers["Accept"] = accept
        body = None
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        try:
            return self.transport(method, url, headers, body)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise PortalError(step, f"cannot reach {urllib.parse.urlsplit(url).netloc}: {reason}") from exc

    def _json(self, step: str, response: Response):
        if response.status != 200:
            raise PortalError(step, f"HTTP {response.status}{_detail(response)}", response.status)
        try:
            data = response.json()
        except ValueError as exc:
            raise PortalError(step, "the answer is not JSON (has the portal changed?)", response.status) from exc
        if not isinstance(data, dict):
            raise PortalError(step, "the answer is not a JSON object (has the portal changed?)", response.status)
        return data

    def login(self, credentials: Credentials) -> None:
        step = "login"
        response = self._call(step, "POST", "auth/v1/login",
                              json_body={"email": credentials.email.strip(), "password": credentials.password.strip()})
        if response.status == 401:
            try:
                body = response.json()
            except ValueError:
                body = None
            user_status = body.get("user_status") if isinstance(body, dict) else None
            raise LoginRejected(step, LOGIN_401_STATUS.get(user_status, "e-mail or password not accepted"), 401)
        data = self._json(step, response)
        token = data.get("access_token") or data.get("accessToken")
        if not token:
            raise PortalError(step, "no access token in the answer (has the portal changed?)", response.status)
        self.access_token = token
        expires = data.get("expires_in") or data.get("expiresIn")
        self.expires_in = int(expires) if isinstance(expires, (int, float, str)) and str(expires).isdigit() else None

    def user(self) -> dict:
        return self._json("account", self._call("account", "GET", "mw/v1/user"))

    def profiles(self) -> list[dict]:
        data = self._json("profiles", self._call("profiles", "GET", "mw/v1/profile/list"))
        return [p for p in data.get("list") or [] if isinstance(p, dict)]

    def bills(self, profile_id: str, since: date | None = None) -> tuple[list[Bill], dict]:
        """The bills of one customer profile, as the portal's bill page asks for them.
        Returns the parsed bills and the raw answer."""
        params = {"groupBy": "PLICO", "report": "true"}
        if since:
            start = datetime(since.year, since.month, since.day, tzinfo=timezone.utc)
            params["emissionDateFrom"] = str(int(start.timestamp() * 1000))
            params["emissionDateTo"] = str(int(datetime.now(timezone.utc).timestamp() * 1000))
        path = f"mw/v1/profile/{urllib.parse.quote(str(profile_id), safe='')}/bill/list"
        data = self._json("bill list", self._call("bill list", "GET", path, params=params))
        return [Bill.from_api(item) for item in data.get("list") or [] if isinstance(item, dict)], data

    def bill_pdf(self, profile_id: str, bill: Bill) -> tuple[bytes, str | None]:
        """The bill's PDF and the file name the portal suggests."""
        step = "bill PDF"
        path = (f"mw/v1/profile/{urllib.parse.quote(str(profile_id), safe='')}"
                f"/bill/export/pdf/{urllib.parse.quote(bill.ids, safe='')}")
        response = self._call(step, "GET", path, accept="application/pdf, */*")
        if response.status != 200:
            raise PortalError(step, f"HTTP {response.status}{_detail(response)}", response.status)
        if not response.body.startswith(b"%PDF"):
            kind = response.headers.get("content-type", "unknown type")
            raise PortalError(step, f"the answer is not a PDF ({kind})", response.status)
        return response.body, _filename(response.headers.get("content-disposition", ""))


def _detail(response: Response) -> str:
    """A short, safe hint from an error body: the portal's message field, if any."""
    try:
        data = response.json()
    except ValueError:
        return ""
    if isinstance(data, dict):
        for key in ("message", "error_description", "error", "title"):
            if isinstance(data.get(key), str) and data[key]:
                return f" ({data[key][:120]})"
    return ""


def _filename(disposition: str) -> str | None:
    for part in disposition.split(";"):
        key, _, value = part.strip().partition("=")
        if key.lower() in ("filename*", "filename") and value:
            value = value.strip('"')
            if value.lower().startswith("utf-8''"):
                value = urllib.parse.unquote(value[7:])
            name = os.path.basename(value)
            return name or None
    return None
