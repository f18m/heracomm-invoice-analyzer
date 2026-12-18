"""The portal client, against a fake transport. All data here is made up."""

import json
import urllib.error
from datetime import date

import pytest

from hera_analyzer import portal
from hera_analyzer.cli import main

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
            return self.overrides[path]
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
