"""The portal client, against a fake transport. All data here is made up."""

import json
import urllib.error
from datetime import date

import pytest

from hera_analyzer import portal
from hera_analyzer.cli import main
from hera_analyzer.models import ReadingKind

EMAIL = "someone@example.com"
PASSWORD = "not-a-real-password"
TOKEN = "fake-access-token"
PDF = b"%PDF-1.7\n fake bill\n%%EOF\n"

PROFILES = {
    "list": [
        {"id": "P-1", "csn": "000111", "type": "PERSON", "fiscalCode": "XXXYYY00A00Z000A", "isDefault": True},
        {"id": "P-2", "csn": "000222", "type": "PERSON", "fiscalCode": "XXXYYY00A00Z000A", "isDefault": False},
    ]
}
BILLS = {
    "P-1": {
        "report": {"status": "PAID"},
        "list": [
            {
                "billIdRefs": "B-10,B-11",
                "emissionDate": 1767222000000,
                "amount": 120.5,  # 2026-01-01 00:00 in Italy
                "supplyAddress": "Via Finta 1",
                "companyServices": [{"type": "ELECTRICITY", "amount": 70.5}, {"type": "GAS", "amount": 50}],
            },
            {
                "billIdRefs": "B-12",
                "emissionDate": "2026-03-02T00:00:00.000Z",
                "amount": 99,
                "companyServices": [{"type": "ELECTRICITY", "amount": 99}],
            },
        ],
    },
    "P-2": {"report": None, "list": []},
}


def reply(status, payload=None, headers=None, raw=None):
    """Return a portal response with a JSON (or raw) body."""
    body = raw if raw is not None else (b"" if payload is None else json.dumps(payload).encode())
    return portal.Response(status, {"content-type": "application/json", **(headers or {})}, body)


class FakePortal:
    """Answers like the portal API; records every request."""

    def __init__(self, login=None, overrides=None):
        """Answer logins with this reply, and these paths with their replies."""
        self.calls = []
        self.login_reply = login or reply(200, {"access_token": TOKEN, "refresh_token": "r", "expires_in": 3600})
        self.overrides = overrides or {}

    def __call__(self, method, url, headers, body):
        """Record the request and answer it like the portal; see portal.Transport."""
        self.calls.append((method, url, headers, body))
        path = url.removeprefix(portal.API_BASE).split("?")[0]
        if path in self.overrides:
            answer = self.overrides[path]
            return answer(url) if callable(answer) else answer
        if path == "auth/v1/login":
            return self.login_reply
        if headers.get("Authorization") != f"Bearer {TOKEN}":
            return reply(401, {"code": 401, "status": "KO", "message": "Unauthorized"})
        if path == "mw/v1/user":
            return reply(200, {"id": "U-1", "email": EMAIL, "fiscalCode": "XXXYYY00A00Z000A"})
        if path == "mw/v1/profile/list":
            return reply(200, PROFILES)
        for profile_id, bills in BILLS.items():
            if path == f"mw/v1/profile/{profile_id}/bill/list":
                return reply(200, bills)
            if path.startswith(f"mw/v1/profile/{profile_id}/bill/export/pdf/"):
                return reply(
                    200,
                    raw=PDF,
                    headers={
                        "content-type": "application/pdf",
                        "content-disposition": "attachment; filename*=UTF-8''bolletta%20marzo.pdf",
                    },
                )
        return reply(404, {"message": "not found"})


def logged_in(fake=None):
    """Return a client signed in to a fake portal."""
    client = portal.PortalClient(fake or FakePortal())
    client.login(portal.Credentials(EMAIL, PASSWORD))
    return client


def test_login_sends_what_the_web_app_sends_and_keeps_the_token():
    """Login sends what the web app sends and keeps the token."""
    fake = FakePortal()
    client = logged_in(fake)
    method, url, headers, body = fake.calls[0]
    assert (method, url) == ("POST", portal.API_BASE + "auth/v1/login")
    assert json.loads(body) == {"email": EMAIL, "password": PASSWORD}
    assert headers["Content-Type"] == "application/json"
    assert headers["X-Bwb-Referer"] == "HERA" and headers["X-Bwb-PlatformId"] == "web"
    assert "Authorization" not in headers
    assert client.access_token == TOKEN and client.expires_in == 3600

    client.user()
    assert fake.calls[1][2]["Authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize(
    "payload, expected",
    [
        ({"user_status": "WAITING_CONFIRMED"}, "registration is not confirmed"),
        ({"user_status": "USERNAME_CHANGE_PENDING"}, "e-mail change is pending"),
        ({"code": 401}, "e-mail or password not accepted"),
        (None, "e-mail or password not accepted"),
        (["unexpected"], "e-mail or password not accepted"),
    ],
)
def test_refused_login_says_why(payload, expected):
    """Refused login says why."""
    client = portal.PortalClient(FakePortal(login=reply(401, payload)))
    with pytest.raises(portal.LoginRejectedError, match=expected):
        client.login(portal.Credentials(EMAIL, PASSWORD))
    assert client.access_token is None


def test_login_answer_without_token_is_an_error():
    """Login answer without token is an error."""
    client = portal.PortalClient(FakePortal(login=reply(200, {"status": "OK"})))
    with pytest.raises(portal.PortalError, match="no access token"):
        client.login(portal.Credentials(EMAIL, PASSWORD))


def test_unreachable_portal_names_the_host():
    """Unreachable portal names the host."""

    def offline(method, url, headers, body):
        """Fail like a portal that cannot be reached."""
        raise urllib.error.URLError("no route to host")

    with pytest.raises(portal.PortalError, match=r"login: cannot reach myhera\.gruppohera\.it"):
        portal.PortalClient(offline).login(portal.Credentials(EMAIL, PASSWORD))


def test_failing_step_is_named_with_the_portal_message():
    """Failing step is named with the portal message."""
    fake = FakePortal(overrides={"mw/v1/profile/list": reply(503, {"message": "servizio non disponibile"})})
    with pytest.raises(portal.PortalError, match=r"profiles: HTTP 503 \(servizio non disponibile\)") as err:
        logged_in(fake).profiles()
    assert err.value.status == 503


def test_html_instead_of_json_is_reported():
    """HTML instead of JSON is reported."""
    fake = FakePortal(overrides={"mw/v1/profile/list": reply(200, raw=b"<html>maintenance</html>")})
    with pytest.raises(portal.PortalError, match="not JSON"):
        logged_in(fake).profiles()


def test_answer_of_the_wrong_shape_is_reported():
    """Answer of the wrong shape is reported."""
    fake = FakePortal(overrides={"mw/v1/profile/list": reply(200, [{"id": "P-1"}])})
    with pytest.raises(portal.PortalError, match="profiles: the answer is not a JSON object"):
        logged_in(fake).profiles()


def test_bill_list_is_read_with_both_date_formats():
    """Read the bill list with dates as epoch milliseconds or ISO strings."""
    client = logged_in()
    bills, raw = client.bills("P-1")
    assert [b.ids for b in bills] == ["B-10,B-11", "B-12"]
    assert [b.issued for b in bills] == [date(2026, 1, 1), date(2026, 3, 2)]
    assert bills[0].services == ("ELECTRICITY", "GAS") and bills[0].amount == 120.5
    assert raw["report"] == {"status": "PAID"}


def test_bill_list_query_matches_the_web_app():
    """Bill list query matches the web app."""
    fake = FakePortal()
    logged_in(fake).bills("P-1", since=date(2020, 1, 1))
    url = fake.calls[-1][1]
    assert "groupBy=PLICO" in url and "report=true" in url
    assert "emissionDateFrom=1577833200000" in url and "emissionDateTo=" in url


def test_bill_pdf_is_downloaded_with_the_portal_file_name():
    """Bill PDF is downloaded with the portal file name."""
    client = logged_in()
    bills, _ = client.bills("P-1")
    content, name = client.bill_pdf("P-1", bills[0])
    assert content == PDF and name == "bolletta marzo.pdf"


def test_bill_pdf_that_is_not_a_pdf_is_refused():
    """Bill PDF that is not a PDF is refused."""
    fake = FakePortal(overrides={"mw/v1/profile/P-1/bill/export/pdf/B-12": reply(200, {"message": "ok"})})
    client = logged_in(fake)
    bills, _ = client.bills("P-1")
    with pytest.raises(portal.PortalError, match="not a PDF"):
        client.bill_pdf("P-1", bills[1])


def test_credentials_from_environment_file_or_prompt(tmp_path):
    """Read credentials from the environment, a password file or prompts."""
    assert portal.Credentials.from_env({"HERA_EMAIL": EMAIL, "HERA_PASSWORD": PASSWORD}) == portal.Credentials(
        EMAIL, PASSWORD
    )
    secret = tmp_path / "pw"
    secret.write_text(PASSWORD + "\n")
    assert portal.Credentials.from_env({"HERA_EMAIL": EMAIL, "HERA_PASSWORD_FILE": str(secret)}).password == PASSWORD
    asked = portal.Credentials.from_env({}, prompt=lambda _: EMAIL, prompt_secret=lambda _: PASSWORD)
    assert asked == portal.Credentials(EMAIL, PASSWORD)
    with pytest.raises(ValueError, match="HERA_EMAIL"):
        portal.Credentials.from_env({"HERA_EMAIL": EMAIL})
    assert PASSWORD not in repr(asked)


# --- hera portal login-check -------------------------------------------------------


@pytest.fixture
def portal_env(monkeypatch):
    """Point `hera` at a fake portal and the test account; return the fake."""
    fake = FakePortal()
    monkeypatch.setattr(portal.UrllibTransport, "__call__", staticmethod(fake))
    monkeypatch.setenv("HERA_EMAIL", EMAIL)
    monkeypatch.setenv("HERA_PASSWORD", PASSWORD)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    return fake


def test_login_check_prints_counts_and_no_personal_data(portal_env, tmp_path, capsys):
    """Login check prints counts and no personal data."""
    assert main(["--data-dir", str(tmp_path / "data"), "portal", "login-check", "--fields"]) == 0
    out = capsys.readouterr().out
    assert "as s***@example.com" in out
    assert "ok      login (token valid 60 min)" in out
    assert "profiles: 2 customer profile(s)" in out
    assert "bills of profile 1: 2, issued 2026-01-01 .. 2026-03-02; ELECTRICITY, GAS" in out
    assert "bills of profile 2: 0" in out
    assert '"billIdRefs": "str"' in out and '"emissionDate": "int"' in out
    assert "Login check passed." in out
    for private in (EMAIL, PASSWORD, TOKEN, "P-1", "B-10", "000111", "XXXYYY00A00Z000A", "Via Finta"):
        assert private not in out
    assert all(method == "GET" for method, *_ in portal_env.calls[1:])  # nothing but the login is a POST


def test_login_check_downloads_the_newest_pdf(portal_env, tmp_path, capsys):
    """Login check downloads the newest PDF."""
    assert main(["portal", "login-check", "--pdf", str(tmp_path / "pdf")]) == 0
    assert (tmp_path / "pdf" / "hera_2026-03-02.pdf").read_bytes() == PDF
    assert portal_env.calls[-1][1].endswith("/bill/export/pdf/B-12")
    assert "portal name 'bolletta marzo.pdf'" in capsys.readouterr().out


def test_login_check_exit_codes(portal_env, monkeypatch, capsys):
    """Exit with 3 when a login is refused and 4 when the portal fails."""
    portal_env.login_reply = reply(401, {"user_status": "WAITING_CONFIRMED"})
    assert main(["portal", "login-check"]) == 3
    assert "FAILED  login: the registration is not confirmed" in capsys.readouterr().err

    portal_env.login_reply = reply(200, {"access_token": TOKEN})
    portal_env.overrides["mw/v1/profile/list"] = reply(500, {"message": "boom"})
    assert main(["portal", "login-check"]) == 4
    assert "FAILED  profiles: HTTP 500 (boom)" in capsys.readouterr().err

    monkeypatch.delenv("HERA_PASSWORD")
    assert main(["portal", "login-check"]) == 2
    assert "HERA_PASSWORD" in capsys.readouterr().err


# --- hera portal readings-check ----------------------------------------------------

# made-up contracts and readings; the codes, serials and readings below must never be printed
READING_CONTRACTS = {
    "list": [
        {
            "id": "C-100",
            "serviceType": "ELECTRIC",
            "status": "ACTIVE",
            "pod": "IT001E99999991",
            "address": "Via Finta 1",
            "meters": [{"id": "M-55555", "serial": "SN44444"}, {"serial": "no id: no request"}],
        },
        {"id": "C-200", "serviceType": "GAS", "status": "ACTIVE", "pod": "88888888888881"},
        {"id": "C-300", "serviceType": "WATER", "status": "CLOSED", "pod": "W-7777"},
        {"id": "C-400", "serviceType": "ENVIRONMENT", "status": "ACTIVE"},
        {"id": "C-500", "serviceType": "GAS", "status": "DEACTIVE", "pod": "88888888888882"},
    ]
}
ELECTRIC_READINGS = {
    "list": [
        {
            "id": "R-1",
            "measurementDate": "2025-03-31T00:00:00",
            "dataType": "EFFETTIVA",
            "measurementStateDecod": "Validata",
            "pod": "IT001E99999991",
            "bands": [{"type": "F1", "activeEnergy": 4321.5}, {"type": "F2", "activeEnergy": 1234.5}],
        },
        {
            "id": "R-2",
            "measurementDate": "2026-01-31T00:00:00",
            "dataType": "STIMATA",
            "measurementStateDecod": "Lotto 2026-01",
            "pod": "IT001E99999991",
            "bands": [{"type": "F1", "activeEnergy": 4400.0}],
        },
    ]
}
GAS_READINGS = {
    "list": [
        {
            "measurementDate": 1735689600000,
            "readType": "EFFETTIVA",
            "meterRead": 9876,
            "installedMeterSerialNumber": "SN55555",
            "pdr": "88888888888881",
        }
    ]
}
# the reading archive, as the portal gives it for water
GAS_ARCHIVE = {
    "list": [
        {
            "type": "REAL",
            "channel": "DEALER",
            "contractId": "C-500",
            "meterId": "M-66666",
            "measurements": [{"type": "GAS", "bands": [{"type": "F0", "value": 7531}], "value": 7531}],
            "date": 1704067200000,
            "status": "VALID",
        }
    ],
    "hasNext": False,
}
LAST_READING = {"meterId": "M-55555", "date": 1767225600000, "type": "REAL", "measurements": [{"value": 8642}]}
XLS = b"\xd0\xcf\x11\xe0 made-up spreadsheet"


def usage_pages(url):
    """Answer the usage of C-100 in two pages of one entry each."""
    page = int(url.split("pageNumber=")[1].split("&")[0])
    entry = {
        "documentId": f"D-9999{page}",
        "usageFromDate": 1735689600000 + page,
        "usageToDate": 1738281600000,
        "readType": "REAL",
        "totalUsage": 31,
    }
    return reply(200, {"list": [entry], "hasNext": page == 0, "total": 2})


def gas_archive(url):
    """Answer an empty archive for C-200 and a reading for C-500."""
    return reply(200, GAS_ARCHIVE if "contractId=C-500" in url else {"list": [], "hasNext": False})


@pytest.fixture
def readings_portal(portal_env):
    """Add contracts, usage and readings to the fake portal; return it."""
    base = "mw/v1/profile/P-1"
    portal_env.overrides.update(
        {
            f"{base}/contract/list": reply(200, READING_CONTRACTS),
            f"{base}/contract/C-100": reply(200, {"id": "C-100", "meters": [{"serial": "SN44444"}]}),
            f"{base}/contract/C-100/usage": usage_pages,
            f"{base}/contract/C-200/usage": reply(404, {"message": "not found"}),
            f"{base}/contract/C-100/meter/M-55555/read/last": reply(200, LAST_READING),
            f"{base}/read/turbobilling/electric": reply(200, ELECTRIC_READINGS),
            f"{base}/read/turbobilling/gas": reply(200, GAS_READINGS),
            f"{base}/read/archive/GAS": gas_archive,
            f"{base}/read/archive/ELECTRIC/export/xls": reply(
                200, raw=XLS, headers={"content-type": "application/vnd.ms-excel"}
            ),
            f"{base}/read/archive/WATER": reply(200, {"IT001E99999991": {"x": 1}, "list": []}),
            "mw/v1/profile/P-2/contract/list": reply(200, {"list": []}),
        }
    )
    return portal_env


def test_readings_check_prints_counts_years_and_categories_only(readings_portal, capsys):
    """Print, per contract and source, counts, years and categories, and no code, serial or reading."""
    assert main(["portal", "readings-check", "--fields"]) == 0
    out = capsys.readouterr().out
    assert "contract 1: ELECTRIC, ACTIVE" in out
    assert (
        "ok      turbobilling readings: 2 entries; measurementDate 2025..2026 (2025:1, 2026:1); "
        "dataType: EFFETTIVA 1, STIMATA 1; measurementStateDecod: Validata 1, <other> 1; bands: F1 2, F2 1" in out
    )
    assert "ok      usage: 2 entries; usageFromDate 2025..2025 (2025:2); readType: REAL 2; 2 pages" in out
    assert "ok      contract: a record of 2 field(s); list meters: 1 entry" in out
    assert "-       archive readings: HTTP 404" in out
    assert "ok      archive export: not JSON (application/vnd.ms-excel, " in out
    assert "ok      last reading: a record of 4 field(s); list measurements: 1 entry" in out
    assert out.count("last reading:") == 1  # a meter without an id is not asked for
    assert "ok      archive readings: no entries" in out  # water: an empty list, beside a key that is a code
    assert "contract 2: GAS, ACTIVE" in out and "-       usage: HTTP 404" in out
    assert "ok      turbobilling readings: 1 entry; measurementDate 2025..2025 (2025:1); readType: EFFETTIVA 1" in out
    assert (
        "ok      archive readings: 1 entry; date 2024..2024 (2024:1); type: REAL 1; status: VALID 1; channel: DEALER 1"
        in out
    )
    assert "contract 3: WATER, CLOSED" in out
    assert "contract 4: ENVIRONMENT, ACTIVE" in out
    assert "contract 5: GAS, DEACTIVE" in out
    fields = json.loads(out[out.index("{") : out.rindex("}") + 1])
    assert fields["archive readings (GAS)"]["list"][0]["meterId"] == "str"  # C-500's, not C-200's empty one
    assert fields["usage (ELECTRIC)"]["list"][0]["documentId"] == "str"
    assert '"installedMeterSerialNumber": "str"' in out and '"<code>"' in out
    assert "Readings check done." in out
    for private in (
        "IT001E99999991",
        "88888888888881",
        "88888888888882",
        "W-7777",
        "SN55555",
        "SN44444",
        "M-55555",
        "M-66666",
        "D-9999",
        "9876",
        "4321",
        "7531",
        "8642",
        "C-100",
        "C-500",
        "Via Finta",
        "P-1",
        "Lotto",
        EMAIL,
        PASSWORD,
        TOKEN,
    ):
        assert private not in out


def test_readings_check_sends_nothing_but_reads(readings_portal):
    """Send GETs only after the login, never the POST that would send a self-reading."""
    assert main(["portal", "readings-check"]) == 0
    calls = readings_portal.calls
    assert calls[0][0] == "POST" and calls[0][1].endswith("auth/v1/login")
    assert all(method == "GET" for method, *_ in calls[1:])
    assert not [url for _, url, *_ in calls if url.split("?")[0].endswith("/read")]
    gas = next(url for _, url, *_ in calls if "/read/turbobilling/gas" in url)
    assert "pdr=88888888888881" in gas and "contractId=C-200" in gas
    export = next(headers for _, url, headers, _ in calls if "/export/xls" in url)
    assert export["Accept"] == "*/*"


def test_reading_requests_per_service():
    """Ask every source that may apply: turbobilling by POD/PDR, every archive, every meter."""
    steps = {
        c["id"]: [(r.step, r.path.split("/P-1/")[1]) for r in portal.reading_requests("P-1", c)]
        for c in READING_CONTRACTS["list"]
    }
    assert steps["C-100"][2:] == [
        ("turbobilling readings", "read/turbobilling/electric"),
        ("archive readings", "read/archive/ELECTRIC"),
        ("archive export", "read/archive/ELECTRIC/export/xls"),
        ("last reading", "contract/C-100/meter/M-55555/read/last"),
    ]
    assert [path for _, path in steps["C-200"][2:]] == [
        "read/turbobilling/gas",
        "read/archive/GAS",
        "read/archive/GAS/export/xls",
    ]
    assert [path for _, path in steps["C-300"][2:]] == ["read/archive/WATER", "read/archive/WATER/export/xls"]
    assert [step for step, _ in steps["C-400"]] == ["contract", "usage"]
    no_code = portal.reading_requests("P-1", {"id": "C-9", "serviceType": "ELECTRIC"})
    assert [r.step for r in no_code] == ["contract", "usage", "archive readings", "archive export"]
    assert portal.reading_requests("P-1", {"serviceType": "GAS"}) == []


def test_probe_reads_pages_up_to_the_limit():
    """Join the pages of a paged answer while it says hasNext, and stop at MAX_PROBE_PAGES."""

    def endless(url):
        page = int(url.split("pageNumber=")[1].split("&")[0])
        return reply(200, {"list": [{"n": page}], "hasNext": True, "total": 999})

    fake = FakePortal(overrides={"mw/v1/u": endless})
    probe = logged_in(fake).probe(portal.ReadRequest("usage", "mw/v1/u", {"pageNumber": "0", "pageSize": "1"}))
    assert probe.status == 200 and probe.pages == portal.MAX_PROBE_PAGES and probe.more
    assert [e["n"] for e in probe.answer["list"]] == list(range(portal.MAX_PROBE_PAGES))
    assert probe.answer["total"] == 999

    fake.overrides["mw/v1/u"] = lambda url: (
        reply(200, {"list": [{"n": 0}], "hasNext": True}) if "pageNumber=0" in url else reply(500, {})
    )
    probe = logged_in(fake).probe(portal.ReadRequest("usage", "mw/v1/u", {"pageNumber": "0", "pageSize": "1"}))
    assert (probe.status, probe.pages, probe.more, len(probe.answer["list"])) == (200, 1, True, 1)


def test_readings_check_exit_codes(readings_portal, capsys):
    """Exit with 4 when the contract list fails, and say so."""
    readings_portal.overrides["mw/v1/profile/P-1/contract/list"] = reply(500, {"message": "boom"})
    assert main(["portal", "readings-check"]) == 4
    assert "FAILED  contracts: HTTP 500 (boom)" in capsys.readouterr().err


# --- meter readings and usage history -------------------------------------------------


def test_archive_readings_take_the_consumption_register():
    """Read the archive: the first measurement that is not reactive energy, its value or its bands' sum."""
    data = {
        "list": [
            {
                "date": 1735689600000,
                "type": "REAL",
                "meterId": "M-1",
                "measurements": [
                    {"type": "ELE_MULTI_REATTIVA", "value": 5, "bands": []},
                    {
                        "type": "ELE_MULTI_ATTIVA",
                        "value": None,
                        "bands": [{"type": "F1", "value": 6}, {"type": "F2", "value": 4.5}],
                    },
                ],
            },
            {
                "date": "2025-02-01T00:00:00",
                "type": "ESTIMATED",
                "meterId": 77,
                "measurements": [{"type": "GAS", "value": 12}],
            },
            {"date": None, "type": "REAL", "measurements": [{"value": 1}]},  # no date
            {"date": 1735689600000, "type": "REAL", "measurements": [{"type": "X", "bands": []}]},  # no value
            "not a record",
        ]
    }
    readings = portal.archive_readings(data)
    assert readings == [
        portal.MeterReading("M-1", date(2025, 1, 1), ReadingKind.ACTUAL, 10.5, (("F1", 6), ("F2", 4.5)), "archive"),
        portal.MeterReading("77", date(2025, 2, 1), ReadingKind.ESTIMATED, 12, (), "archive"),
    ]
    assert portal.archive_readings({"list": None}) == portal.archive_readings([]) == []


def test_turbobilling_readings_as_the_portal_pages_read_them():
    """Read electricity bands of activeEnergy and gas meterRead; an unknown kind stays unknown."""
    electric = portal.turbobilling_readings(ELECTRIC_READINGS, "electricity")
    assert [(r.read_on, r.kind, r.value, r.bands) for r in electric] == [
        (date(2025, 3, 31), ReadingKind.ACTUAL, 5556.0, (("F1", 4321.5), ("F2", 1234.5))),
        (date(2026, 1, 31), ReadingKind.ESTIMATED, 4400.0, (("F1", 4400.0),)),
    ]
    gas = portal.turbobilling_readings(GAS_READINGS, "gas")
    assert gas == [portal.MeterReading("SN55555", date(2025, 1, 1), ReadingKind.ACTUAL, 9876, (), "turbobilling")]
    assert portal.reading_kind("boh") == ReadingKind.UNKNOWN


def test_usage_entries_are_read_with_their_bill():
    """Read the usage history; entries without dates or quantity are skipped."""
    data = {
        "list": [
            {
                "documentId": 123,
                "usageFromDate": 1735689600000,
                "usageToDate": 1738281600000,
                "readType": "REAL",
                "totalUsage": 80.5,
            },
            {"usageFromDate": 1735689600000, "usageToDate": 1738281600000, "readType": "ESTIMATED", "totalUsage": 3},
            {"usageFromDate": 1738281600000, "usageToDate": 1735689600000, "totalUsage": 3},  # ends before it starts
            {"usageFromDate": 1735689600000, "usageToDate": 1738281600000, "totalUsage": None},
        ]
    }
    assert portal.usage_entries(data) == [
        portal.UsageEntry("123", date(2025, 1, 1), date(2025, 1, 31), 80.5, ReadingKind.ACTUAL),
        portal.UsageEntry("", date(2025, 1, 1), date(2025, 1, 31), 3, ReadingKind.ESTIMATED),
    ]


def test_client_reads_every_source_and_skips_missing_ones(readings_portal):
    """Read usage (every page), turbobilling and the archive; a source answering 404 gives nothing."""
    client = logged_in(readings_portal)
    contracts = {c["id"]: c for c in READING_CONTRACTS["list"]}
    electric = client.readings("P-1", contracts["C-100"])  # its archive answers 404
    assert [r.source for r in electric.readings] == ["turbobilling", "turbobilling"]
    assert len(electric.usage) == 2  # two pages
    gas = client.readings("P-1", contracts["C-500"])  # usage 404; archive and turbobilling have one each
    assert sorted(r.source for r in gas.readings) == ["archive", "turbobilling"] and gas.usage == []
    assert not [u for _, u, *_ in readings_portal.calls if "/export/" in u or "/read/last" in u]


def test_client_readings_fail_on_any_other_answer(readings_portal):
    """Raise on a source that fails with anything but 404."""
    readings_portal.overrides["mw/v1/profile/P-1/read/archive/WATER"] = reply(503, {"message": "busy"})
    contract = READING_CONTRACTS["list"][2]
    with pytest.raises(portal.PortalError, match="archive readings: HTTP 503"):
        logged_in(readings_portal).readings("P-1", contract)
