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
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hera_analyzer import __version__

API_BASE = "https://myhera.gruppohera.it/api/"
PORTAL_ORIGIN = "https://servizionlineb2c.gruppohera.it"
TIMEOUT_S = 30
# Safety stop when following the bill list's pages (`hasNext`).
MAX_PAGES = 100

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


# The portal's service types and the utilities this program reads.
SERVICE_UTILITY = {"ELECTRIC": "electricity", "ELECTRICITY": "electricity", "GAS": "gas", "WATER": "water"}
# How the portal marks a cancelled bill: billReversionState, and the reverserBillId of each
# cancelled part.
REVERSED = "REVERSED"
PARTIALLY_REVERSED = "PARTIALLY_REVERSED"


@dataclass(frozen=True)
class BillService:
    """One service billed in a portal bill (an icon on the portal): ELECTRIC, GAS, WATER,
    ENVIRONMENT (waste, TARI) or OTHER."""
    type: str
    bill_id_ref: str | None
    amount: float | None
    reverser_bill_id: str | None
    reverser_bill_date: date | None


@dataclass(frozen=True)
class Bill:
    """One entry of the portal's bill list: a bundle (plico) that can hold the bills of
    several services. `raw` is the portal's own record (it holds personal data)."""
    ids: str            # billIdRefs: what the PDF download takes
    issued: date | None
    amount: float | None
    services: tuple[str, ...]
    raw: dict
    due: date | None = None
    supply_codes: tuple[str, ...] = ()
    document_type: str | None = None
    document_available: bool | None = None
    reversion_state: str | None = None
    service_lines: tuple[BillService, ...] = ()
    # The supply contracts the bundle bills. The bill list leaves podOrPdr empty; the
    # contract list (PortalClient.contracts) gives each contract's POD/PDR.
    contract_ids: tuple[str, ...] = ()

    @classmethod
    def from_api(cls, item: dict) -> "Bill":
        lines = tuple(
            BillService(
                type=str(s.get("type") or "").upper(),
                bill_id_ref=_text(s.get("billIdRef")),
                amount=_number(s.get("amount")),
                reverser_bill_id=_text(s.get("reverserBillId")),
                reverser_bill_date=_to_date(s.get("reverserBillDate")),
            )
            for s in item.get("companyServices") or [] if isinstance(s, dict)
        )
        types = {line.type for line in lines if line.type}
        if not types:  # fall back to the contracts the bundle belongs to
            types = {str(c.get("type") or "").upper() for c in item.get("contractServiceTypeList") or []
                     if isinstance(c, dict) and c.get("type")}
        available = item.get("documentAvailable")
        return cls(
            ids=str(item.get("billIdRefs") or item.get("id") or ""),
            issued=_to_date(item.get("emissionDate")),
            amount=_number(item.get("amount")),
            services=tuple(sorted(types)),
            raw=item,
            due=_to_date(item.get("expireDate")),
            supply_codes=tuple(c.strip() for c in str(item.get("podOrPdr") or "").split(",") if c.strip()),
            document_type=_text(item.get("documentType")),
            document_available=available if isinstance(available, bool) else None,
            reversion_state=_text(item.get("billReversionState")),
            service_lines=lines,
            contract_ids=tuple(sorted({str(c) for c in [item.get("contractId")] + [
                x.get("contractId") for x in item.get("contractServiceTypeList") or [] if isinstance(x, dict)]
                if c not in (None, "")})),
        )

    @property
    def utilities(self) -> set[str]:
        """The utilities this program reads that the bundle bills."""
        return {SERVICE_UTILITY[t] for t in self.services if t in SERVICE_UTILITY}

    def cancelled_utilities(self) -> set[str]:
        """Utilities whose bill in this bundle was cancelled (reversed) by a later document."""
        if self.reversion_state == REVERSED:
            return set(self.utilities)
        return {SERVICE_UTILITY[line.type] for line in self.service_lines
                if line.reverser_bill_id and line.type in SERVICE_UTILITY}


def contract_codes(contracts: list[dict]) -> dict[str, tuple[str, ...]]:
    """contract id -> the codes its bills can be matched on, from PortalClient.contracts:
    its POD/PDR, and the contract id itself, which water bills print as "Codice contratto"
    (water has no POD/PDR; the portal's water "pod" is a code no bill prints)."""
    codes = {}
    for c in contracts:
        if c.get("id") in (None, ""):
            continue
        contract_id = str(c["id"]).strip()
        code = c.get("pod") or (c.get("activationTracking") or {}).get("podPdr")
        codes[contract_id] = tuple(dict.fromkeys(x for x in (str(code).strip() if code else None, contract_id) if x))
    return codes


def _text(value) -> str | None:
    return str(value) if value not in (None, "") else None


def _number(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _rome():
    try:
        return ZoneInfo("Europe/Rome")
    except ZoneInfoNotFoundError:
        # no time zone database: the portal's timestamps are midnight in Italy, which
        # UTC+2 maps to the right day in both winter (UTC+1) and summer (UTC+2) time
        return timezone(timedelta(hours=2))


def _to_date(value) -> date | None:
    """The portal's dates are epoch milliseconds (midnight in Italy) or ISO strings."""
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
            return datetime.fromtimestamp(int(value) / 1000, tz=_rome()).date()
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except (ValueError, OverflowError, OSError):
        return None


# --- accounts ------------------------------------------------------------------------

CONFIG_NAME = "portal.toml"


@dataclass(frozen=True)
class Account:
    name: str
    credentials: Credentials


def load_accounts(config_path: Path, environ: dict[str, str] | None = None) -> list[Account]:
    """The Hera accounts to use. From config_path (the data folder's portal.toml) if it exists:

        [[account]]
        name = "casa"                              # how this program refers to the account
        email = "you@example.com"
        password_file = "/run/secrets/hera_casa"   # or: password_env = "HERA_PASSWORD_CASA"

    The password itself is never in the file. Without the file, one account named "default"
    from HERA_EMAIL and HERA_PASSWORD (or HERA_PASSWORD_FILE). Raises ValueError if something
    is missing."""
    env = os.environ if environ is None else environ
    if not config_path.exists():
        return [Account("default", credentials_from_env(env))]
    try:
        config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{config_path}: {exc}") from exc
    entries = config.get("account")
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"{config_path}: no [[account]] entries")
    accounts, seen = [], set()
    for number, entry in enumerate(entries, start=1):
        where = f"{config_path}, account {number}"
        if "password" in entry:
            raise ValueError(f"{where}: put the password in a file (password_file) or an environment "
                             "variable (password_env), not in portal.toml")
        name, email = str(entry.get("name") or "").strip(), str(entry.get("email") or "").strip()
        if not name or not email:
            raise ValueError(f"{where}: name and email are required")
        if name in seen:
            raise ValueError(f"{where}: name {name!r} used twice")
        seen.add(name)
        if entry.get("password_file"):
            path = Path(str(entry["password_file"])).expanduser()
            try:
                password = path.read_text(encoding="utf-8").rstrip("\r\n")
            except OSError as exc:
                raise ValueError(f"{where}: cannot read password_file: {exc.strerror}") from exc
        elif entry.get("password_env"):
            password = env.get(str(entry["password_env"]), "")
            if not password:
                raise ValueError(f"{where}: environment variable {entry['password_env']} is not set")
        else:
            raise ValueError(f"{where}: set password_file or password_env")
        if not password:
            raise ValueError(f"{where}: the password is empty")
        accounts.append(Account(name, Credentials(email, password)))
    return accounts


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

    def contracts(self, profile_id: str) -> list[dict]:
        """The supply contracts of a customer profile: id, serviceType, status, pod (its
        POD or PDR), address. Personal data: never print it."""
        path = f"mw/v1/profile/{urllib.parse.quote(str(profile_id), safe='')}/contract/list"
        data = self._json("contracts", self._call("contracts", "GET", path))
        return [c for c in data.get("list") or [] if isinstance(c, dict)]

    def bills(self, profile_id: str, since: date | None = None) -> tuple[list[Bill], dict]:
        """The bills of one customer profile, as the portal's bill page asks for them,
        following further pages while the answer says `hasNext`. Returns the parsed bills
        and the first page's raw answer."""
        params = {"groupBy": "PLICO", "report": "true"}
        if since:
            start = datetime(since.year, since.month, since.day, tzinfo=_rome())
            params["emissionDateFrom"] = str(int(start.timestamp() * 1000))
            params["emissionDateTo"] = str(int(datetime.now(timezone.utc).timestamp() * 1000))
        path = f"mw/v1/profile/{urllib.parse.quote(str(profile_id), safe='')}/bill/list"
        bills: list[Bill] = []
        seen: set[str] = set()
        first: dict | None = None
        for page in range(MAX_PAGES):
            page_params = params if page == 0 else {**params, "pageNumber": str(page)}
            data = self._json("bill list", self._call("bill list", "GET", path, params=page_params))
            first = first if first is not None else data
            new = [Bill.from_api(i) for i in data.get("list") or [] if isinstance(i, dict)]
            new = [b for b in new if b.ids not in seen]
            seen.update(b.ids for b in new)
            bills.extend(new)
            if not data.get("hasNext") or not new:
                break
        return bills, first or {}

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
