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
import re
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hera_analyzer import __version__
from hera_analyzer.models import ReadingKind, Utility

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


@dataclass(frozen=True, slots=True)
class Response:
    """An HTTP response.

    Attributes:
        status: The HTTP status.
        headers: The headers, names in lowercase.
        body: The body.
    """

    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        """Return the body decoded as JSON (None if empty).

        Raises:
            ValueError: If the body is not JSON.
        """
        return json.loads(self.body.decode("utf-8")) if self.body else None


class Transport(Protocol):
    """Sends one HTTP request; tests hand the client a fake one."""

    def __call__(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> Response:
        """Send a request and return the response, whatever its status.

        Args:
            method: GET or POST.
            url: The full URL.
            headers: The request headers.
            body: The request body, if any.

        Returns:
            The response.
        """
        ...


class UrllibTransport:
    """HTTP through the standard library. HTTP error statuses are returned, not raised."""

    def __init__(self, timeout: float = TIMEOUT_S) -> None:
        """Give up on a request after this many seconds."""
        self.timeout = timeout

    def __call__(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> Response:
        """Send a request; see Transport."""
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as reply:
                return Response(reply.status, {k.lower(): v for k, v in reply.headers.items()}, reply.read())
        except urllib.error.HTTPError as exc:
            return Response(exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read())


class PortalError(Exception):
    """The portal could not be reached or answered something unexpected."""

    def __init__(self, step: str, message: str, status: int | None = None) -> None:
        """Describe a failure.

        Args:
            step: What the client was doing (login, bill list, ...).
            message: What went wrong; never personal data.
            status: The HTTP status, if there was an answer.
        """
        super().__init__(f"{step}: {message}")
        self.step = step
        self.status = status


class LoginRejectedError(PortalError):
    """The portal refused the credentials, or the account needs action on the website."""


class PdfRefusedError(PortalError):
    """The portal answered that it cannot give a bill's PDF, e.g. for an old bill.

    Hera no longer offers the PDFs of bills older than a cutoff its website states; the API
    keeps listing those bills but answers their PDF with "HTTP 400 (Generic Error)". The
    cutoff may move (e.g. a rolling retention window), so the answer is what counts, never
    the bill's date.
    """


# Answers to a PDF download that mean "not this bill", not "try again later": the session
# and rate-limit statuses (401, 403, 408, 429) and the 5xx ones stay ordinary failures.
PDF_REFUSED_STATUSES = frozenset({400, 404, 410})


# What a 401 on login means, from the `user_status` the portal returns with it.
LOGIN_401_STATUS = {
    "WAITING_CONFIRMED": "the registration is not confirmed yet: follow the link in Hera's e-mail",
    "USERNAME_CHANGE_PENDING": "an e-mail change is pending: confirm it from Hera's e-mail",
}


@dataclass(frozen=True, slots=True)
class Credentials:
    """An account's sign-in; the password is kept out of repr().

    Attributes:
        email: The account's e-mail.
        password: Its password.
    """

    email: str
    password: str = field(repr=False)

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        prompt: Callable[[str], str] | None = None,
        prompt_secret: Callable[[str], str] | None = None,
    ) -> Credentials:
        """Read HERA_EMAIL, and HERA_PASSWORD or HERA_PASSWORD_FILE.

        HERA_PASSWORD_FILE names a file holding the password, e.g. a Docker secret.

        Args:
            environ: The environment (default: os.environ).
            prompt: Asks for the e-mail when it is not set.
            prompt_secret: Asks for the password, without echo, when it is not set.

        Returns:
            The credentials.

        Raises:
            ValueError: If the e-mail or the password is missing.
        """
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
        return cls(email, password)


# The portal's service types and the utilities this program reads.
SERVICE_UTILITY = {"ELECTRIC": "electricity", "ELECTRICITY": "electricity", "GAS": "gas", "WATER": "water"}
# How the portal marks a cancelled bill: billReversionState, and the reverserBillId of each
# cancelled part.
REVERSED = "REVERSED"
PARTIALLY_REVERSED = "PARTIALLY_REVERSED"


@dataclass(frozen=True, slots=True)
class BillService:
    """One service billed in a portal bill (an icon on the portal).

    Attributes:
        type: ELECTRIC, GAS, WATER, ENVIRONMENT (waste, TARI) or OTHER.
        bill_id_ref: The service bill's id.
        amount: Its amount.
        reverser_bill_id: The document that cancelled it, if any.
        reverser_bill_date: When it was cancelled.
    """

    type: str
    bill_id_ref: str | None
    amount: float | None
    reverser_bill_id: str | None
    reverser_bill_date: date | None


@dataclass(frozen=True, slots=True)
class Bill:
    """One entry of the portal's bill list: a bundle (plico) that can hold several services' bills.

    Attributes:
        ids: billIdRefs, what the PDF download takes.
        issued: The issue date.
        amount: The amount due.
        services: The service types billed, sorted.
        raw: The portal's own record (it holds personal data: never print it).
        due: The due date.
        supply_codes: POD/PDR codes (the bill list leaves them empty; the sync fills them in
            from the contract list).
        document_type: The portal's document type.
        document_available: Whether the portal offers the PDF; None if it does not say.
        reversion_state: REVERSED or PARTIALLY_REVERSED when the bill was cancelled.
        service_lines: The services billed, one line each.
        contract_ids: The supply contracts billed; PortalClient.contracts gives their POD/PDR.
    """

    ids: str
    issued: date | None
    amount: float | None
    services: tuple[str, ...]
    raw: dict[str, Any]
    due: date | None = None
    supply_codes: tuple[str, ...] = ()
    document_type: str | None = None
    document_available: bool | None = None
    reversion_state: str | None = None
    service_lines: tuple[BillService, ...] = ()
    contract_ids: tuple[str, ...] = ()

    @classmethod
    def from_api(cls, item: dict[str, Any]) -> Bill:
        """Read one record of the portal's bill list.

        Args:
            item: The record, as the portal sends it.

        Returns:
            The bill.
        """
        lines = tuple(
            BillService(
                type=str(s.get("type") or "").upper(),
                bill_id_ref=_text(s.get("billIdRef")),
                amount=_number(s.get("amount")),
                reverser_bill_id=_text(s.get("reverserBillId")),
                reverser_bill_date=portal_date(s.get("reverserBillDate")),
            )
            for s in item.get("companyServices") or []
            if isinstance(s, dict)
        )
        types = {line.type for line in lines if line.type}
        if not types:  # fall back to the contracts the bundle belongs to
            types = {
                str(c.get("type") or "").upper()
                for c in item.get("contractServiceTypeList") or []
                if isinstance(c, dict) and c.get("type")
            }
        available = item.get("documentAvailable")
        return cls(
            ids=str(item.get("billIdRefs") or item.get("id") or ""),
            issued=portal_date(item.get("emissionDate")),
            amount=_number(item.get("amount")),
            services=tuple(sorted(types)),
            raw=item,
            due=portal_date(item.get("expireDate")),
            supply_codes=tuple(c.strip() for c in str(item.get("podOrPdr") or "").split(",") if c.strip()),
            document_type=_text(item.get("documentType")),
            document_available=available if isinstance(available, bool) else None,
            reversion_state=_text(item.get("billReversionState")),
            service_lines=lines,
            contract_ids=tuple(
                sorted(
                    {
                        str(c)
                        for c in [item.get("contractId")]
                        + [
                            x.get("contractId")
                            for x in item.get("contractServiceTypeList") or []
                            if isinstance(x, dict)
                        ]
                        if c not in (None, "")
                    }
                )
            ),
        )

    @property
    def utilities(self) -> set[str]:
        """The utilities this program reads that the bundle bills."""
        return {SERVICE_UTILITY[t] for t in self.services if t in SERVICE_UTILITY}

    def cancelled_utilities(self) -> set[str]:
        """Utilities whose bill in this bundle was cancelled (reversed) by a later document."""
        if self.reversion_state == REVERSED:
            return set(self.utilities)
        return {
            SERVICE_UTILITY[line.type]
            for line in self.service_lines
            if line.reverser_bill_id and line.type in SERVICE_UTILITY
        }


def contract_codes(contracts: list[dict[str, Any]]) -> dict[str, tuple[str, ...]]:
    """Return the codes each contract's bills can be matched on.

    They are its POD/PDR, and the contract id itself, which water bills print as "Codice
    contratto" (water has no POD/PDR; the portal's water "pod" is a code no bill prints).

    Args:
        contracts: The contract list, from PortalClient.contracts.

    Returns:
        The codes, by contract id.
    """
    codes = {}
    for c in contracts:
        if c.get("id") in (None, ""):
            continue
        contract_id = str(c["id"]).strip()
        code = c.get("pod") or (c.get("activationTracking") or {}).get("podPdr")
        codes[contract_id] = tuple(dict.fromkeys(x for x in (str(code).strip() if code else None, contract_id) if x))
    return codes


@dataclass(frozen=True, slots=True)
class ReadRequest:
    """One read-only API request about a supply contract, for `hera portal readings-check`.

    Attributes:
        step: What it reads, for people (e.g. "archive readings").
        path: The API path.
        params: The query parameters; with "pageNumber" the answer comes in pages.
        accept: The Accept header, when the answer is not JSON (an export).
    """

    step: str
    path: str
    params: dict[str, str] = field(default_factory=dict)
    accept: str | None = None


@dataclass(frozen=True, slots=True)
class Probe:
    """The answer to a ReadRequest.

    Attributes:
        status: The HTTP status (of the first page).
        answer: The JSON answer, its pages' "list" joined; None when it is not JSON.
        content_type: The answer's media type, e.g. "application/json".
        size: The size of the answer in bytes, all pages.
        pages: How many pages were read.
        more: Whether pages are left unread (MAX_PROBE_PAGES reached, or a page failed).
    """

    status: int
    answer: Any
    content_type: str
    size: int
    pages: int = 1
    more: bool = False


# pages of one answer read at most by PortalClient.probe (50 entries each)
MAX_PROBE_PAGES = 20

# the reading archive of each service, as the portal names it in read/archive/{name}
READING_ARCHIVES = (
    (("ELE",), "ELECTRIC"),
    (("GAS",), "GAS"),
    (("WATER", "ACQUA"), "WATER"),
    (("HEAT", "TELERISC"), "HEATING"),
)


def reading_requests(profile_id: str, contract: dict[str, Any]) -> list[ReadRequest]:
    """Return the requests that read a contract's details, usage and meter readings.

    The portal has several sources of readings, and which ones hold data depends on the
    supply (distributor, meter, offer), not only on the service: each is asked for every
    contract it may apply to. They are GETs the portal's own pages make, or made on the
    portal before (the archive of electricity and gas, and its Excel export):

    - the contract, and its usage history (one entry per billed period);
    - electricity and gas: the "turbobilling" readings, by POD/PDR;
    - every service: the reading archive, and its Excel export;
    - every meter of the contract: its last reading.

    The portal's POST to .../read sends a self-reading to Hera: it is never made.

    Args:
        profile_id: The customer profile's id.
        contract: One record of PortalClient.contracts.

    Returns:
        The requests; none for a contract without an id.
    """
    if contract.get("id") in (None, ""):
        return []
    profile = urllib.parse.quote(str(profile_id), safe="")
    contract_id = str(contract["id"]).strip()
    quoted = urllib.parse.quote(contract_id, safe="")
    code = contract.get("pod") or (contract.get("activationTracking") or {}).get("podPdr")
    service = str(contract.get("serviceType") or "").upper()
    base = f"mw/v1/profile/{profile}"
    by_contract = {"contractId": contract_id}
    requests = [
        ReadRequest("contract", f"{base}/contract/{quoted}"),
        ReadRequest("usage", f"{base}/contract/{quoted}/usage", {"pageNumber": "0", "pageSize": "50"}),
    ]
    if service.startswith("ELE") and code:
        turbo = {"pod": str(code), **by_contract}
        requests.append(ReadRequest("turbobilling readings", f"{base}/read/turbobilling/electric", turbo))
    elif service.startswith("GAS") and code:
        turbo = {"pdr": str(code), **by_contract}
        requests.append(ReadRequest("turbobilling readings", f"{base}/read/turbobilling/gas", turbo))
    archive = next((name for prefixes, name in READING_ARCHIVES if service.startswith(prefixes)), None)
    if archive:
        requests.append(ReadRequest("archive readings", f"{base}/read/archive/{archive}", by_contract))
        requests.append(
            ReadRequest("archive export", f"{base}/read/archive/{archive}/export/xls", by_contract, accept="*/*")
        )
    for meter in contract.get("meters") or []:
        if isinstance(meter, dict) and meter.get("id") not in (None, ""):
            meter_id = urllib.parse.quote(str(meter["id"]).strip(), safe="")
            requests.append(ReadRequest("last reading", f"{base}/contract/{quoted}/meter/{meter_id}/read/last"))
    return requests


# --- meter readings and usage history -------------------------------------------------

# how the portal says a reading or a usage entry was taken
READING_KINDS = {
    "REAL": ReadingKind.ACTUAL,
    "EFFETTIVA": ReadingKind.ACTUAL,
    "ACTUAL": ReadingKind.ACTUAL,
    "ESTIMATED": ReadingKind.ESTIMATED,
    "STIMATA": ReadingKind.ESTIMATED,
}


def reading_kind(value: object) -> ReadingKind:
    """Return the kind of a reading from the portal's type (REAL, ESTIMATED, EFFETTIVA...)."""
    return READING_KINDS.get(str(value or "").strip().upper(), ReadingKind.UNKNOWN)


@dataclass(frozen=True, slots=True)
class MeterReading:
    """What a meter's register showed on a day, as the portal lists it.

    Attributes:
        meter_id: The meter (personal data: never print it).
        read_on: The day of the reading.
        kind: Read on the meter, or estimated.
        value: The register: the total of all bands.
        bands: The register per time band (F1, F2...), when the portal gives them.
        source: Where it was listed: "archive" or "turbobilling".
    """

    meter_id: str
    read_on: date
    kind: ReadingKind
    value: float
    bands: tuple[tuple[str, float], ...]
    source: str


@dataclass(frozen=True, slots=True)
class UsageEntry:
    """One billed period of the portal's usage history (contract/{id}/usage).

    Attributes:
        document_ref: The portal's id of the bill it comes from ("" when missing).
        start: Its first day.
        end: Its last day.
        quantity: The consumption of the period.
        kind: Whether the bill read the meter or estimated.
    """

    document_ref: str
    start: date
    end: date
    quantity: float
    kind: ReadingKind


def _register(measurements: object) -> tuple[float, tuple[tuple[str, float], ...]] | None:
    """Return the register value and bands of a reading's measurements.

    A reading can hold several measurements (active and reactive energy, power): the first
    one that is not reactive energy or power is the consumption register. Its value is the
    measurement's own, else the sum of its bands.
    """
    if not isinstance(measurements, list):
        return None
    for m in measurements:
        if not isinstance(m, dict) or re.search(r"REAT|POT", str(m.get("type") or "").upper()):
            continue
        bands = tuple(
            (str(b.get("type") or ""), v)
            for b in m.get("bands") or []
            if isinstance(b, dict) and (v := _number(b.get("value"))) is not None
        )
        value = _number(m.get("value"))
        if value is None and bands:
            value = sum(v for _, v in bands)
        if value is not None:
            return value, bands
    return None


def archive_readings(data: object) -> list[MeterReading]:
    """Read the reading archive's answer (read/archive/{service}); unreadable entries are skipped.

    Args:
        data: The answer: {"list": [{date, type, meterId, measurements: [...]}, ...]}.

    Returns:
        The readings.
    """
    readings = []
    for e in data.get("list") or [] if isinstance(data, dict) else []:
        if not isinstance(e, dict) or not (day := portal_date(e.get("date"))):
            continue
        register = _register(e.get("measurements"))
        if register is None:
            continue
        meter = _text(e.get("meterId")) or ""
        readings.append(MeterReading(meter, day, reading_kind(e.get("type")), register[0], register[1], "archive"))
    return readings


def turbobilling_readings(data: object, utility: str) -> list[MeterReading]:
    """Read the "turbobilling" readings' answer, as the portal's own pages read it.

    Electricity entries have measurementDate, dataType and bands of activeEnergy; gas ones
    measurementDate, readType, meterRead and installedMeterSerialNumber. Unreadable
    entries are skipped.

    Args:
        data: The answer: {"list": [...]}.
        utility: "electricity" or "gas".

    Returns:
        The readings.
    """
    readings = []
    for e in data.get("list") or [] if isinstance(data, dict) else []:
        if not isinstance(e, dict) or not (day := portal_date(e.get("measurementDate"))):
            continue
        if utility == Utility.ELECTRICITY:
            bands = tuple(
                (str(b.get("type") or ""), v)
                for b in e.get("bands") or []
                if isinstance(b, dict) and (v := _number(b.get("activeEnergy"))) is not None
            )
            if bands:
                meter = _text(e.get("pod")) or ""
                kind = reading_kind(e.get("dataType"))
                readings.append(MeterReading(meter, day, kind, sum(v for _, v in bands), bands, "turbobilling"))
        elif (value := _number(e.get("meterRead"))) is not None:
            meter = _text(e.get("installedMeterSerialNumber")) or ""
            readings.append(MeterReading(meter, day, reading_kind(e.get("readType")), value, (), "turbobilling"))
    return readings


def usage_entries(data: object) -> list[UsageEntry]:
    """Read the usage history's answer (contract/{id}/usage); unreadable entries are skipped.

    Args:
        data: The answer: {"list": [{documentId, usageFromDate, usageToDate, readType, totalUsage}, ...]}.

    Returns:
        The entries.
    """
    entries = []
    for e in data.get("list") or [] if isinstance(data, dict) else []:
        if not isinstance(e, dict):
            continue
        start, end = portal_date(e.get("usageFromDate")), portal_date(e.get("usageToDate"))
        quantity = _number(e.get("totalUsage"))
        if start and end and end >= start and quantity is not None:
            ref = _text(e.get("documentId")) or ""
            entries.append(UsageEntry(ref, start, end, quantity, reading_kind(e.get("readType"))))
    return entries


@dataclass(frozen=True, slots=True)
class ContractReadings:
    """A supply contract's meter readings and usage history.

    Attributes:
        readings: The meter readings, from every source that has some.
        usage: The usage history.
    """

    readings: list[MeterReading]
    usage: list[UsageEntry]


def _text(value: object) -> str | None:
    """Return a portal value as text; None when it is missing or empty."""
    return str(value) if value not in (None, "") else None


def _number(value: object) -> float | None:
    """Return a portal value as a number; None when it is not one."""
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _rome() -> tzinfo:
    """Return Italy's time zone, or a fixed stand-in without a time zone database."""
    try:
        return ZoneInfo("Europe/Rome")
    except ZoneInfoNotFoundError:
        # no time zone database: the portal's timestamps are midnight in Italy, which
        # UTC+2 maps to the right day in both winter (UTC+1) and summer (UTC+2) time
        return timezone(timedelta(hours=2))


def portal_date(value: object) -> date | None:
    """Read one of the portal's dates: epoch milliseconds (midnight in Italy) or an ISO string.

    Args:
        value: The value, as the portal sends it.

    Returns:
        The date, or None when there is none or it cannot be read.
    """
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


@dataclass(frozen=True, slots=True)
class Account:
    """A Hera account to sign in to.

    Attributes:
        name: How this program refers to the account.
        credentials: Its sign-in.
    """

    name: str
    credentials: Credentials


def load_accounts(config_path: Path, environ: Mapping[str, str] | None = None) -> list[Account]:
    """Return the Hera accounts to use.

    From config_path (the data folder's portal.toml) if it exists::

        [[account]]
        name = "casa"                              # how this program refers to the account
        email = "you@example.com"
        password_file = "/run/secrets/hera_casa"   # or: password_env = "HERA_PASSWORD_CASA"

    The password itself is never in the file. Without the file, one account named "default"
    from HERA_EMAIL and HERA_PASSWORD (or HERA_PASSWORD_FILE).

    Args:
        config_path: The portal.toml file.
        environ: The environment (default: os.environ).

    Returns:
        The accounts.

    Raises:
        ValueError: If the file is invalid or a value is missing.
    """
    env = os.environ if environ is None else environ
    if not config_path.exists():
        return [Account("default", Credentials.from_env(env))]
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
            raise ValueError(
                f"{where}: put the password in a file (password_file) or an environment "
                "variable (password_env), not in portal.toml"
            )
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
    """Reads the bills of a Hera account through the portal's API; it never writes to the account.

    Attributes:
        access_token: The bearer token, once signed in.
        expires_in: The token's validity in seconds, if the portal says.
    """

    def __init__(self, transport: Transport | None = None, api_base: str = API_BASE) -> None:
        """Talk to the portal.

        Args:
            transport: Sends the HTTP requests (default: the standard library).
            api_base: The API's base URL.
        """
        self.transport: Transport = transport or UrllibTransport()
        self.api_base = api_base
        self.access_token: str | None = None
        self.expires_in: int | None = None

    def _call(
        self,
        step: str,
        method: str,
        path: str,
        *,
        json_body: object = None,
        params: dict[str, str] | None = None,
        accept: str | None = None,
    ) -> Response:
        """Send one API request, authenticated once signed in.

        Raises:
            PortalError: If the portal cannot be reached.
        """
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

    def _json(self, step: str, response: Response) -> dict[str, Any]:
        """Return a successful response's JSON object.

        Raises:
            PortalError: If the status is not 200 or the body is not a JSON object.
        """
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
        """Sign in; the token is kept for the following calls.

        Raises:
            LoginRejectedError: If the portal refuses the credentials.
            PortalError: If the portal fails.
        """
        step = "login"
        response = self._call(
            step,
            "POST",
            "auth/v1/login",
            json_body={"email": credentials.email.strip(), "password": credentials.password.strip()},
        )
        if response.status == 401:
            try:
                body = response.json()
            except ValueError:
                body = None
            user_status = str(body.get("user_status")) if isinstance(body, dict) else ""
            raise LoginRejectedError(step, LOGIN_401_STATUS.get(user_status, "e-mail or password not accepted"), 401)
        data = self._json(step, response)
        token = data.get("access_token") or data.get("accessToken")
        if not token:
            raise PortalError(step, "no access token in the answer (has the portal changed?)", response.status)
        self.access_token = token
        expires = data.get("expires_in") or data.get("expiresIn")
        self.expires_in = int(expires) if isinstance(expires, (int, float, str)) and str(expires).isdigit() else None

    def user(self) -> dict[str, Any]:
        """Return the signed-in user's record (personal data: never print it)."""
        return self._json("account", self._call("account", "GET", "mw/v1/user"))

    def profiles(self) -> list[dict[str, Any]]:
        """Return the account's customer profiles (personal data: never print them)."""
        data = self._json("profiles", self._call("profiles", "GET", "mw/v1/profile/list"))
        return [p for p in data.get("list") or [] if isinstance(p, dict)]

    def contracts(self, profile_id: str) -> list[dict[str, Any]]:
        """Return the supply contracts of a customer profile.

        Each has id, serviceType, status, pod (its POD or PDR) and address. Personal data:
        never print it.
        """
        path = f"mw/v1/profile/{urllib.parse.quote(str(profile_id), safe='')}/contract/list"
        data = self._json("contracts", self._call("contracts", "GET", path))
        return [c for c in data.get("list") or [] if isinstance(c, dict)]

    def probe(self, request: ReadRequest) -> Probe:
        """Send one read-only request and return its answer, whatever its status.

        Only GETs are sent: this is how `hera portal readings-check` looks at endpoints
        whose answers are not known yet. A paged answer is read while it says `hasNext`,
        up to MAX_PROBE_PAGES pages, and its lists are joined.

        Args:
            request: The request.

        Returns:
            The answer.

        Raises:
            PortalError: If the portal cannot be reached.
        """
        response = self._call(request.step, "GET", request.path, params=request.params, accept=request.accept)
        content_type = response.headers.get("content-type", "").split(";")[0].strip()
        size = len(response.body)
        try:
            answer = response.json()
        except ValueError:
            return Probe(response.status, None, content_type, size)
        if response.status != 200 or "pageNumber" not in request.params or not isinstance(answer, dict):
            return Probe(response.status, answer, content_type, size)
        records = list(answer.get("list") or [])
        more = bool(answer.get("hasNext"))
        pages = 1
        page: Any
        while more and pages < MAX_PROBE_PAGES:
            params = {**request.params, "pageNumber": str(int(request.params["pageNumber"]) + pages)}
            response = self._call(request.step, "GET", request.path, params=params, accept=request.accept)
            try:
                page = response.json() if response.status == 200 else None
            except ValueError:
                page = None
            if not isinstance(page, dict):
                break
            records.extend(page.get("list") or [])
            size += len(response.body)
            pages += 1
            more = bool(page.get("hasNext"))
        return Probe(200, {**answer, "list": records}, content_type, size, pages, more)

    def readings(self, profile_id: str, contract: dict[str, Any]) -> ContractReadings:
        """Return a supply contract's meter readings and usage history.

        The sources are those of reading_requests: the usage history (every page), the
        "turbobilling" readings and the reading archive. A source the portal does not have
        for this contract (HTTP 404) gives nothing; any other failure is raised.

        Args:
            profile_id: The customer profile's id.
            contract: One record of PortalClient.contracts.

        Returns:
            The readings and the usage history.

        Raises:
            PortalError: If a source fails, or the portal cannot be reached.
        """
        utility = SERVICE_UTILITY.get(str(contract.get("serviceType") or "").upper(), "")
        readings: list[MeterReading] = []
        usage: list[UsageEntry] = []
        for request in reading_requests(profile_id, contract):
            if request.step not in ("usage", "turbobilling readings", "archive readings"):
                continue
            probe = self.probe(request)
            if probe.status == 404:
                continue
            if probe.status != 200 or not isinstance(probe.answer, dict):
                detail = f"HTTP {probe.status}" if probe.status != 200 else "the answer is not a JSON object"
                raise PortalError(request.step, detail, probe.status)
            if probe.more:
                raise PortalError(request.step, f"more than {MAX_PROBE_PAGES} pages")
            if request.step == "usage":
                usage.extend(usage_entries(probe.answer))
            elif request.step == "archive readings":
                readings.extend(archive_readings(probe.answer))
            else:
                readings.extend(turbobilling_readings(probe.answer, utility))
        return ContractReadings(readings, usage)

    def bills(self, profile_id: str, since: date | None = None) -> tuple[list[Bill], dict[str, Any]]:
        """Return the bills of one customer profile, as the portal's bill page asks for them.

        Further pages are read while the answer says `hasNext`.

        Args:
            profile_id: The profile's id.
            since: Only bills issued since this day (default: what the portal returns
                without a date filter).

        Returns:
            The bills, and the first page's raw answer.
        """
        params = {"groupBy": "PLICO", "report": "true"}
        if since:
            start = datetime(since.year, since.month, since.day, tzinfo=_rome())
            params["emissionDateFrom"] = str(int(start.timestamp() * 1000))
            params["emissionDateTo"] = str(int(datetime.now(UTC).timestamp() * 1000))
        path = f"mw/v1/profile/{urllib.parse.quote(str(profile_id), safe='')}/bill/list"
        bills: list[Bill] = []
        seen: set[str] = set()
        first: dict[str, Any] | None = None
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
        """Download a bill's PDF.

        Args:
            profile_id: The id of the profile the bill belongs to.
            bill: The bill.

        Returns:
            The PDF, and the file name the portal suggests.

        Raises:
            PdfRefusedError: If the portal answers that it has no PDF for this bill.
            PortalError: If the download fails or the answer is not a PDF.
        """
        step = "bill PDF"
        path = (
            f"mw/v1/profile/{urllib.parse.quote(str(profile_id), safe='')}"
            f"/bill/export/pdf/{urllib.parse.quote(bill.ids, safe='')}"
        )
        response = self._call(step, "GET", path, accept="application/pdf, */*")
        if response.status in PDF_REFUSED_STATUSES:
            raise PdfRefusedError(step, f"HTTP {response.status}{_detail(response)}", response.status)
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
    """Return the file name of a Content-Disposition header, without any folder."""
    for part in disposition.split(";"):
        key, _, value = part.strip().partition("=")
        if key.lower() in ("filename*", "filename") and value:
            value = value.strip('"')
            if value.lower().startswith("utf-8''"):
                value = urllib.parse.unquote(value[7:])
            name = os.path.basename(value)
            return name or None
    return None
