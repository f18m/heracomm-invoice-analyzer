"""`hera portal sync` against a fake portal. All data here is made up."""

import json
import urllib.parse
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from conftest import GAS_PAGE, PDR, POD, WATER_CONTRACT, legacy_bill, make_pdf, water_bill
from hera_analyzer import portal, sync
from hera_analyzer.analysis import DailyUsage
from hera_analyzer.cli import main
from hera_analyzer.importer import Importer

EMAIL = "someone@example.com"
EMAIL_2 = "other@example.com"
PASSWORD = "not-a-real-password"


def millis(day: date) -> int:
    """How the portal sends dates: midnight in Italy, in epoch milliseconds."""
    return int(datetime(day.year, day.month, day.day, tzinfo=ZoneInfo("Europe/Rome")).timestamp() * 1000)


CONTRACTS = {}  # contract id -> POD/PDR, for every code a test bundle names


def contract_id(code):
    """Return the fake contract id of a supply code, registering it in the contract list."""
    CONTRACTS[f"C-{code}"] = code
    return f"C-{code}"


def bundle(
    ids,
    issued: date,
    services,
    codes=(POD,),
    available=True,
    state="NOT_REVERSED",
    reversed_types=(),
    listed_codes=False,
):
    """Return a bill-list entry as the real portal sends it.

    podOrPdr is empty and the supplies are named by contract id (the fake's contract list
    gives their codes).

    Args:
        ids: Its billIdRefs.
        issued: Its issue date.
        services: The service types it bills, e.g. ["ELECTRIC", "GAS"].
        codes: The supply codes of its contracts, in the order of services.
        available: Whether the portal offers its PDF.
        state: Its billReversionState.
        reversed_types: The service types cancelled by a later document.
        listed_codes: Fill podOrPdr after all.
    """
    return {
        "billIdRefs": ids,
        "emissionDate": millis(issued),
        "expireDate": millis(issued) + 20 * 86_400_000,
        "amount": 100.0,
        "podOrPdr": ",".join(codes) if listed_codes else None,
        "documentAvailable": available,
        "contractId": contract_id(codes[0]) if codes else None,
        "contractServiceTypeList": [
            {"contractId": contract_id(c), "type": t} for c, t in zip(codes, services, strict=False)
        ],
        "billReversionState": state,
        "documentType": "FATTURA",
        "accountHolderFirstName": "Nome",
        "supplyAddress": "Via Finta 1",
        "companyServices": [
            {
                "type": t,
                "amount": 50.0,
                "billIdRef": ids,
                "reverserBillId": "R-1" if t in reversed_types else None,
                "reverserBillDate": millis(issued) + 86_400_000 if t in reversed_types else None,
            }
            for t in services
        ],
    }


class FakePortal:
    """The portal API for a few accounts: bills per account and profile, PDFs by billIdRefs."""

    def __init__(self, tmp_path):
        """Start with one account, one empty profile and no PDFs."""
        self.tmp_path = tmp_path
        self.bills = {EMAIL: {"P-1": []}}
        self.pdfs = {}
        self.failing = set()
        self.refused = set()
        self.page_size = None
        self.calls = []
        self.contracts_fail = False
        self.services = {}  # supply code -> the contract's serviceType (default "X": no readings)
        self.answers = {}  # path (without the profile) and contractId -> a reading or usage answer

    def pdf(self, ids, pages):
        """Offer a made-up PDF with these pages for this bill."""
        self.pdfs[ids] = make_pdf(self.tmp_path / "portal" / f"{ids}.pdf", pages).read_bytes()

    def __call__(self, method, url, headers, body):
        """Record the request and answer it like the portal; see portal.Transport."""
        parts = urllib.parse.urlsplit(url)
        path = parts.path.removeprefix("/api/")
        query = dict(urllib.parse.parse_qsl(parts.query))
        self.calls.append((method, path, query))
        if path == "auth/v1/login":
            email = json.loads(body)["email"]
            if email not in self.bills or json.loads(body)["password"] != PASSWORD:
                return reply(401, {"code": 401})
            return reply(200, {"access_token": f"token-{email}"})
        email = headers.get("Authorization", "").removeprefix("Bearer token-")
        if email not in self.bills:
            return reply(401, {"message": "Unauthorized"})
        profiles = self.bills[email]
        if path == "mw/v1/user":
            return reply(200, {"id": "U-1"})
        if path == "mw/v1/profile/list":
            return reply(200, {"list": [{"id": p} for p in profiles]})
        for profile_id, items in profiles.items():
            if path == f"mw/v1/profile/{profile_id}/contract/list":
                if self.contracts_fail:
                    return reply(500, {"message": "errore temporaneo"})
                named = {c["contractId"] for b in items for c in b["contractServiceTypeList"]}
                return reply(
                    200,
                    {
                        "list": [
                            {
                                "id": i,
                                "pod": CONTRACTS[i],
                                "serviceType": self.services.get(CONTRACTS[i], "X"),
                                "status": "ACTIVE",
                            }
                            for i in sorted(named)
                            if i in CONTRACTS
                        ]
                    },
                )
            if path == f"mw/v1/profile/{profile_id}/bill/list":
                if self.page_size is None:
                    return reply(200, {"list": items, "hasNext": False})
                page = int(query.get("pageNumber", 0))
                chunk = items[page * self.page_size : (page + 1) * self.page_size]
                return reply(200, {"list": chunk, "hasNext": (page + 1) * self.page_size < len(items)})
            rest = path.removeprefix(f"mw/v1/profile/{profile_id}/")
            if (rest, query.get("contractId")) in self.answers:
                return self.answers[(rest, query.get("contractId"))]
            if rest.endswith("/usage") and (rest, None) in self.answers:
                return self.answers[(rest, None)]
            prefix = f"mw/v1/profile/{profile_id}/bill/export/pdf/"
            if path.startswith(prefix):
                ids = urllib.parse.unquote(path.removeprefix(prefix))
                if ids in self.failing:
                    return reply(500, {"message": "errore temporaneo"})
                if ids in self.refused:  # what Hera answers for an old bill
                    return reply(400, {"message": "Generic Error"})
                if ids in self.pdfs:
                    return portal.Response(200, {"content-type": "application/pdf"}, self.pdfs[ids])
        return reply(404, {"message": "not found"})

    def downloads(self):
        """Return the billIdRefs of the PDFs downloaded so far."""
        return [p.rsplit("/", 1)[1] for m, p, q in self.calls if "/bill/export/pdf/" in p]


def reply(status, payload):
    """Return a portal response with a JSON body."""
    return portal.Response(status, {"content-type": "application/json"}, json.dumps(payload).encode())


@pytest.fixture
def hera_portal(tmp_path, monkeypatch):
    """Point `hera` at a fake portal with one account; return the fake."""
    fake = FakePortal(tmp_path)
    monkeypatch.setattr(portal.UrllibTransport, "__call__", staticmethod(fake))
    monkeypatch.setattr(sync, "PAUSE_S", 0)
    monkeypatch.setenv("HERA_EMAIL", EMAIL)
    monkeypatch.setenv("HERA_PASSWORD", PASSWORD)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    return fake


def hera(data, *args):
    """Run `hera` on the test's data folder and return its exit code."""
    return main(["--data-dir", str(data.root), *args])


def import_by_hand(conn, data, tmp_path):
    """The January-February 2025 electricity and gas bill, issued 10.03.2025, from a file."""
    make_pdf(tmp_path / "by_hand" / "bolletta.pdf", [legacy_bill(), GAS_PAGE])
    Importer(conn, data).import_paths([tmp_path / "by_hand"])
    DailyUsage(conn).rebuild()


def standard_portal(fake):
    """List four bundles on the fake portal.

    They are the one imported by hand, a newer electricity bill, a waste bill and a water
    bill without PDF.
    """
    fake.bills[EMAIL]["P-1"] = [
        bundle("100", date(2025, 3, 11), ["ELECTRIC", "GAS"], codes=(POD, PDR.lstrip("0"))),
        bundle("200", date(2025, 5, 12), ["ELECTRIC"]),
        bundle("300", date(2025, 6, 1), ["ENVIRONMENT"], codes=()),
        bundle("400", date(2025, 7, 1), ["WATER"], codes=("W-1",), available=False),
    ]
    fake.pdf("100", [legacy_bill(), GAS_PAGE])
    fake.pdf("200", [legacy_bill(start="01.03.2025", end="30.04.2025", issued="12.05.2025")])


def statuses(conn):
    """Return the recorded status of each portal bill, by billIdRefs."""
    return dict(conn.execute("SELECT bill_id_refs, status FROM portal_bills").fetchall())


def test_first_sync_downloads_only_what_is_missing(hera_portal, conn, data, tmp_path, capsys):
    """First sync downloads only what is missing."""
    import_by_hand(conn, data, tmp_path)
    standard_portal(hera_portal)

    assert hera(data, "portal", "sync", "-v") == 0
    out = capsys.readouterr().out
    assert hera_portal.downloads() == ["200"]
    assert statuses(conn) == {"100": "matched", "200": "downloaded", "300": "out_of_scope", "400": "unavailable"}
    assert "Account default (s***@example.com)" in out
    assert "1 customer profile(s), 4 bill(s) listed, issued 2025-03-11 .. 2025-07-01" in out
    assert "ok      2025-05-12 ELECTRIC: 1 period(s)" in out
    assert "1  found among the imported bills" in out and "1  downloaded and imported" in out
    assert "INFO    [portal_bill_missing] account default: bill issued 2025-07-01 (WATER)" in out
    for private in (PASSWORD, "Via Finta", "Nome", "P-1"):
        assert private not in out

    doc = conn.execute(
        "SELECT source, original_name FROM documents d JOIN portal_bills b ON b.document_id = d.id"
        " WHERE b.bill_id_refs = '200'"
    ).fetchone()
    assert tuple(doc) == ("portal", "hera_2025-05-12.pdf")
    assert conn.execute("SELECT COUNT(*) FROM v_periods WHERE utility = 'electricity'").fetchone()[0] == 2
    services = conn.execute(
        "SELECT type, utility FROM portal_bill_services s JOIN portal_bills b"
        " ON b.id = s.portal_bill_id WHERE b.bill_id_refs = '100' ORDER BY type"
    ).fetchall()
    assert [tuple(s) for s in services] == [("ELECTRIC", "electricity"), ("GAS", "gas")]


def test_second_sync_downloads_nothing(hera_portal, conn, data, tmp_path, capsys):
    """Second sync downloads nothing."""
    import_by_hand(conn, data, tmp_path)
    standard_portal(hera_portal)
    hera(data, "portal", "sync")
    hera_portal.calls.clear()

    assert hera(data, "portal", "sync") == 0
    assert hera_portal.downloads() == []
    assert "2  already in the archive" in capsys.readouterr().out
    assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 2


def test_cancelled_bill_is_kept_but_not_counted(hera_portal, conn, data, tmp_path, capsys):
    """Cancelled bill is kept but not counted."""
    import_by_hand(conn, data, tmp_path)
    standard_portal(hera_portal)
    hera(data, "portal", "sync")
    before = conn.execute("SELECT SUM(quantity) FROM v_yearly_usage WHERE utility = 'electricity'").fetchone()[0]
    assert before == 700  # 350 kWh in each of the two bills

    # Hera cancels the May bill after it was first synced
    hera_portal.bills[EMAIL]["P-1"][1] = bundle(
        "200", date(2025, 5, 12), ["ELECTRIC"], state="REVERSED", reversed_types=["ELECTRIC"]
    )
    assert hera(data, "portal", "sync", "-v") == 0
    out = capsys.readouterr().out
    assert "cancelled by Hera: 1 REVERSED (not counted)" in out
    assert "[cancelled_bill] hera_2025-05-12.pdf electricity 2025-03-01..2025-04-30" in out
    after = conn.execute("SELECT SUM(quantity) FROM v_yearly_usage WHERE utility = 'electricity'").fetchone()[0]
    assert after == 350
    assert conn.execute("SELECT COUNT(*) FROM v_periods").fetchone()[0] == 3  # still in the database

    assert hera(data, "list", "--utility", "electricity") == 0
    listing = capsys.readouterr().out.splitlines()
    assert "(cancelled by Hera, not counted)" in next(line for line in listing if "2025-03-01" in line)
    assert "(cancelled" not in next(line for line in listing if "2025-01-01" in line)


def test_partly_cancelled_bundle_cancels_only_that_service(hera_portal, conn, data, tmp_path):
    """Partly cancelled bundle cancels only that service."""
    import_by_hand(conn, data, tmp_path)
    hera_portal.bills[EMAIL]["P-1"] = [
        bundle(
            "100",
            date(2025, 3, 10),
            ["ELECTRIC", "GAS"],
            codes=(POD, PDR),
            state="PARTIALLY_REVERSED",
            reversed_types=["GAS"],
        )
    ]
    assert hera(data, "portal", "sync") == 0
    cancelled = conn.execute(
        "SELECT p.utility FROM v_cancelled_periods c JOIN v_periods p ON p.period_id = c.period_id"
    ).fetchall()
    assert [r[0] for r in cancelled] == ["gas"]
    assert conn.execute("SELECT COUNT(*) FROM daily_usage WHERE utility = 'gas'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM daily_usage WHERE utility = 'electricity'").fetchone()[0] == 59


def test_failed_download_is_retried_next_time(hera_portal, conn, data, tmp_path, capsys):
    """Failed download is retried next time."""
    standard_portal(hera_portal)
    hera_portal.failing.add("200")
    assert hera(data, "portal", "sync") == 4
    out = capsys.readouterr().out
    assert "FAILED  2025-05-12 ELECTRIC: bill PDF: HTTP 500 (errore temporaneo)" in out
    assert statuses(conn)["200"] == "failed"
    assert "WARNING [portal_bill_missing]" in out and "download failed" in out

    hera_portal.failing.clear()
    assert hera(data, "portal", "sync") == 0
    assert statuses(conn)["200"] == "downloaded"


def test_refused_pdf_does_not_fail_the_sync(hera_portal, conn, data, tmp_path, capsys):
    """A PDF the portal refuses (HTTP 400) is noted as unavailable, asked for again, and not a failure."""
    standard_portal(hera_portal)
    hera_portal.refused.add("200")
    assert hera(data, "portal", "sync", "-v") == 0
    out = capsys.readouterr().out
    assert "no PDF  2025-05-12 ELECTRIC: the portal refused it: bill PDF: HTTP 400 (Generic Error)" in out
    assert "no PDF offered by the portal" in out
    assert statuses(conn)["200"] == "unavailable"
    assert "INFO    [portal_bill_missing]" in out and "the portal offers no PDF (the portal refused it" in out
    assert "WARNING [portal_bill_missing]" not in out

    hera_portal.refused.clear()  # should the portal offer it after all, the next sync takes it
    assert hera(data, "portal", "sync") == 0
    assert statuses(conn)["200"] == "downloaded"
    assert hera_portal.downloads() == ["100", "200", "200"]


def test_dry_run_changes_nothing(hera_portal, conn, data, tmp_path, capsys):
    """Dry run changes nothing."""
    import_by_hand(conn, data, tmp_path)
    standard_portal(hera_portal)
    assert hera(data, "portal", "sync", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "1  to download" in out and "1  found among the imported bills" in out
    assert "would download 2025-05-12 ELECTRIC (nearest imported bill with its POD/PDR is 63 days away)" in out
    assert "imported bills usable for matching: 1 of 1" in out and "hera reparse" not in out
    assert "Dry run: nothing downloaded or recorded." in out
    assert hera_portal.downloads() == []
    assert conn.execute("SELECT COUNT(*) FROM portal_bills").fetchone()[0] == 0


def test_same_file_as_one_imported_is_linked_not_duplicated(hera_portal, conn, data, tmp_path, capsys):
    """Same file as one imported is linked not duplicated."""
    hera_portal.bills[EMAIL]["P-1"] = [bundle("500", date(2025, 3, 30), ["ELECTRIC"], codes=("IT999E99999999",))]
    hera_portal.pdf("500", [legacy_bill(issued="30.03.2025")])
    (tmp_path / "by_hand").mkdir()
    (tmp_path / "by_hand" / "copy.pdf").write_bytes(hera_portal.pdfs["500"])
    Importer(conn, data).import_paths([tmp_path / "by_hand"])  # its POD differs from the portal's: no date match

    assert hera(data, "portal", "sync") == 0
    assert hera_portal.downloads() == ["500"]
    assert statuses(conn) == {"500": "matched"}
    assert "2025-03-30 ELECTRIC: same file as one already imported" in capsys.readouterr().out
    assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1


def test_bill_list_pages_are_followed(hera_portal, conn, data):
    """Bill list pages are followed."""
    hera_portal.page_size = 2
    hera_portal.bills[EMAIL]["P-1"] = [bundle(str(n), date(2025, 1, n), ["ENVIRONMENT"], codes=()) for n in range(1, 6)]
    assert hera(data, "portal", "sync") == 0
    assert len(statuses(conn)) == 5
    pages = [q.get("pageNumber") for m, p, q in hera_portal.calls if p.endswith("/bill/list")]
    assert pages == [None, "1", "2"]


def test_matching_tolerates_a_few_days_and_code_formats():
    """Matching tolerates a few days and code formats."""
    imported = [
        sync.ImportedBill(1, sync.normalize_code(PDR), date(2025, 3, 10)),
        sync.ImportedBill(2, POD, date(2025, 5, 12)),
    ]
    near = portal.Bill.from_api(
        bundle("1", date(2025, 3, 15), ["GAS"], codes=("1",), listed_codes=True)
    )  # 5 days, seen on real bills
    far = portal.Bill.from_api(bundle("2", date(2025, 3, 18), ["GAS"], codes=(PDR,), listed_codes=True))
    other_supply = portal.Bill.from_api(bundle("3", date(2025, 5, 12), ["GAS"], codes=(PDR,), listed_codes=True))
    spaced = portal.Bill.from_api(
        bundle("4", date(2025, 5, 11), ["ELECTRIC"], codes=(f" {POD.lower()} ",), listed_codes=True)
    )
    assert sync.BillMatcher(imported, set()).find(near) == 1
    assert sync.BillMatcher(imported, set()).find(far) is None
    assert sync.BillMatcher(imported, set()).find(other_supply) is None
    assert sync.BillMatcher(imported, set()).find(spaced) == 2
    assert sync.BillMatcher(imported, {2}).find(spaced) is None  # already linked to another portal bill

    assert sync.BillMatcher(imported).no_match_reason(far) == "nearest imported bill with its POD/PDR is 8 days away"
    assert (
        sync.BillMatcher(imported).no_match_reason(other_supply)
        == "nearest imported bill with its POD/PDR is 63 days away"
    )
    unknown = portal.Bill.from_api(
        bundle("5", date(2025, 3, 10), ["GAS"], codes=("99999999999999",), listed_codes=True)
    )
    assert (
        sync.BillMatcher(imported)
        .no_match_reason(unknown)
        .startswith("no imported bill has its POD/PDR; portal code looks like 99999999999999, imported ones like ")
    )
    assert sync.code_shape("IT001E0012**34") == "AA999A9999**99"
    no_code = portal.Bill.from_api(bundle("6", date(2025, 3, 10), ["WATER"], codes=(), listed_codes=True))
    assert sync.BillMatcher(imported).no_match_reason(no_code) == "the portal lists no POD/PDR for it or its contracts"


def test_dry_run_says_when_imported_bills_cannot_be_matched(hera_portal, conn, data, tmp_path, capsys):
    """Bills imported without POD/PDR (e.g. before a reparse) cannot be matched: say so."""
    make_pdf(tmp_path / "old" / "a.pdf", [legacy_bill(pod=None)])
    Importer(conn, data).import_paths([tmp_path / "old"])
    standard_portal(hera_portal)
    assert hera(data, "portal", "sync", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "imported bills usable for matching: 0 of 1" in out
    assert "run `hera reparse`" in out
    assert "would download 2025-03-11 ELECTRIC, GAS (no imported bill has its POD/PDR" in out


def test_codes_come_from_the_contract_list(hera_portal, conn, data, tmp_path):
    """Take the supply codes from the contract list.

    The real bill list leaves podOrPdr empty. A podOrPdr the portal does fill is used as it is.
    """
    import_by_hand(conn, data, tmp_path)
    bills = hera_portal.bills[EMAIL]["P-1"] = [bundle("100", date(2025, 3, 11), ["ELECTRIC", "GAS"], codes=(POD, PDR))]
    assert bills[0]["podOrPdr"] is None and len(bills[0]["contractServiceTypeList"]) == 2
    client = portal.PortalClient()
    report = sync.PortalSync(Importer(conn, data), client).sync(
        portal.Account("default", portal.Credentials(EMAIL, PASSWORD)), dry_run=True
    )
    assert report.actions == {"matched": 1}

    listed = bundle("100", date(2025, 3, 11), ["ELECTRIC"], codes=(POD,), listed_codes=True)
    listed["contractServiceTypeList"], listed["contractId"] = [], None
    hera_portal.bills[EMAIL]["P-1"] = [listed]
    report = sync.PortalSync(Importer(conn, data), client).sync(
        portal.Account("default", portal.Credentials(EMAIL, PASSWORD)), dry_run=True
    )
    assert report.actions == {"matched": 1}


def test_a_contract_missing_from_the_contract_list_is_explained(hera_portal, conn, data, tmp_path, capsys):
    """A contract missing from the contract list is explained."""
    import_by_hand(conn, data, tmp_path)
    orphan = bundle("100", date(2025, 3, 11), ["ELECTRIC"], codes=(POD,))
    orphan["contractServiceTypeList"] = [{"contractId": "C-gone", "type": "ELECTRIC"}]
    orphan["contractId"] = "C-gone"
    hera_portal.bills[EMAIL]["P-1"] = [orphan]
    assert hera(data, "portal", "sync", "--dry-run") == 0
    assert "(the portal lists no POD/PDR for it or its contracts)" in capsys.readouterr().out


def test_no_download_when_the_contract_list_fails(hera_portal, conn, data, tmp_path, capsys):
    """Without codes every bill would look new and be downloaded again: stop instead."""
    import_by_hand(conn, data, tmp_path)
    standard_portal(hera_portal)
    hera_portal.contracts_fail = True
    assert hera(data, "portal", "sync") == 4
    assert hera_portal.downloads() == []
    assert conn.execute("SELECT COUNT(*) FROM portal_bills").fetchone()[0] == 0


# --- accounts ----------------------------------------------------------------------


def write_config(data, text):
    """Write the data folder's portal.toml."""
    data.root.mkdir(parents=True, exist_ok=True)
    (data.root / "portal.toml").write_text(text)


def test_accounts_from_portal_toml(hera_portal, conn, data, tmp_path, monkeypatch, capsys):
    """Accounts from portal TOML."""
    secret = tmp_path / "secret"
    secret.write_text(PASSWORD + "\n")
    monkeypatch.setenv("HERA_PASSWORD_2", PASSWORD)
    write_config(
        data,
        f'''
[[account]]
name = "casa"
email = "{EMAIL}"
password_file = "{secret}"

[[account]]
name = "mare"
email = "{EMAIL_2}"
password_env = "HERA_PASSWORD_2"
''',
    )
    standard_portal(hera_portal)
    hera_portal.bills[EMAIL_2] = {"P-9": [bundle("900", date(2025, 2, 1), ["OTHER"], codes=())]}

    assert hera(data, "portal", "sync") == 0
    out = capsys.readouterr().out
    assert "Account casa (s***@example.com)" in out and "Account mare (o***@example.com)" in out
    accounts = conn.execute("SELECT account, COUNT(*) FROM portal_bills GROUP BY account ORDER BY account").fetchall()
    assert [tuple(a) for a in accounts] == [("casa", 4), ("mare", 1)]

    assert hera(data, "portal", "login-check", "--account", "mare") == 0
    out = capsys.readouterr().out
    assert "(account mare)" in out and "(account casa)" not in out
    assert hera(data, "portal", "sync", "--account", "nope") == 2


def test_one_refused_account_does_not_stop_the_others(hera_portal, conn, data, monkeypatch, capsys):
    """One refused account does not stop the others."""
    monkeypatch.setenv("WRONG", "wrong-password")
    monkeypatch.setenv("RIGHT", PASSWORD)
    write_config(
        data,
        f'[[account]]\nname = "a"\nemail = "{EMAIL_2}"\npassword_env = "WRONG"\n'
        f'[[account]]\nname = "b"\nemail = "{EMAIL}"\npassword_env = "RIGHT"\n',
    )
    hera_portal.bills[EMAIL_2] = {}
    standard_portal(hera_portal)
    assert hera(data, "portal", "sync") == 3
    assert "FAILED  login: e-mail or password not accepted" in capsys.readouterr().err
    assert conn.execute("SELECT DISTINCT account FROM portal_bills").fetchall()[0][0] == "b"


@pytest.mark.parametrize(
    "text, message",
    [
        ('[[account]]\nname = "a"\nemail = "x@example.com"\npassword = "secret"\n', "not in portal.toml"),
        ('[[account]]\nname = "a"\nemail = "x@example.com"\n', "set password_file or password_env"),
        ('[[account]]\nname = "a"\nemail = "x@example.com"\npassword_env = "UNSET_VAR"\n', "UNSET_VAR is not set"),
        (
            '[[account]]\nname = "a"\nemail = "x@example.com"\npassword_file = "/nonexistent/pw"\n',
            "cannot read password_file",
        ),
        ('[[account]]\nemail = "x@example.com"\npassword_env = "HOME"\n', "name and email are required"),
        (
            '[[account]]\nname = "a"\nemail = "x@example.com"\npassword_env = "HOME"\n'
            '[[account]]\nname = "a"\nemail = "y@example.com"\npassword_env = "HOME"\n',
            "used twice",
        ),
        ('name = "a"\n', "no [[account]] entries"),
        ("[[account]\n", "portal.toml"),
    ],
)
def test_bad_portal_toml_is_explained(tmp_path, text, message):
    """Bad portal TOML is explained."""
    config = tmp_path / "portal.toml"
    config.write_text(text)
    with pytest.raises(ValueError, match=message.replace("[", r"\[")):
        portal.load_accounts(config, {"HOME": "/home/x"})


def test_without_portal_toml_the_environment_is_one_account(tmp_path):
    """Without portal TOML the environment is one account."""
    accounts = portal.load_accounts(tmp_path / "portal.toml", {"HERA_EMAIL": EMAIL, "HERA_PASSWORD": PASSWORD})
    assert [(a.name, a.credentials.email) for a in accounts] == [("default", EMAIL)]


def test_water_bills_match_on_the_contract_code(hera_portal, conn, data, tmp_path, monkeypatch):
    """Match water bills on the contract code.

    Water has no POD/PDR: its bills print the contract code, which is the portal's contract
    id (the portal's own water code is printed on no bill).
    """
    make_pdf(tmp_path / "w" / "acqua.pdf", water_bill(first=True))
    Importer(conn, data).import_paths([tmp_path / "w"])
    monkeypatch.setitem(CONTRACTS, WATER_CONTRACT, "123456789012345")
    water = bundle("700", date(2025, 8, 27), ["WATER"], codes=())
    water["contractServiceTypeList"] = [{"contractId": WATER_CONTRACT, "type": "WATER"}]
    hera_portal.bills[EMAIL]["P-1"] = [water]
    report = sync.PortalSync(Importer(conn, data), portal.PortalClient()).sync(
        portal.Account("default", portal.Credentials(EMAIL, PASSWORD)), dry_run=True
    )
    assert report.actions == {"matched": 1}


# --- readings ---------------------------------------------------------------------


def readings_portal(fake):
    """List the standard bundles; give the electricity contract readings and usage, the gas one a failing archive."""
    standard_portal(fake)
    fake.services = {POD: "ELECTRIC", PDR.lstrip("0"): "GAS", "W-1": "WATER"}
    fake.answers[("read/archive/ELECTRIC", f"C-{POD}")] = reply(
        200,
        {
            "list": [
                {"date": millis(date(2025, 5, 1)), "type": "REAL", "meterId": "M-1", "measurements": [{"value": 1000}]},
                {
                    "date": millis(date(2025, 5, 31)),
                    "type": "REAL",
                    "meterId": "M-1",
                    "measurements": [{"value": 1300}],
                },
                {
                    "date": millis(date(2025, 6, 15)),
                    "type": "ESTIMATED",
                    "meterId": "M-1",
                    "measurements": [{"value": 1450}],
                },
            ],
            "hasNext": False,
        },
    )
    fake.answers[(f"contract/C-{POD}/usage", None)] = reply(
        200,
        {
            "list": [
                {
                    "documentId": "D-1",
                    "usageFromDate": millis(date(2025, 3, 1)),
                    "usageToDate": millis(date(2025, 4, 30)),
                    "readType": "REAL",
                    "totalUsage": 610,
                }
            ],
            "hasNext": False,
        },
    )
    fake.answers[("read/archive/GAS", f"C-{PDR.lstrip('0')}")] = reply(500, {"message": "errore temporaneo"})


def test_sync_stores_readings_and_fills_the_days_no_bill_covers(hera_portal, conn, data, tmp_path, capsys):
    """Store each matched contract's readings and usage, fill the gap after the bills, and go on past a failure."""
    import_by_hand(conn, data, tmp_path)
    readings_portal(hera_portal)

    assert hera(data, "portal", "sync") == 0  # the failing gas archive does not fail the sync
    out = capsys.readouterr().out
    assert (
        "  readings: 3 meter reading(s) (3 new), 1 usage entry (1 new); 1 contract(s) match no supply yet" in out
    )  # the water contract: no water bill imported
    assert "    not read  gas readings: archive readings: HTTP 500\n" in out
    sources = dict(conn.execute("SELECT source, COUNT(*) FROM daily_usage WHERE utility = 'electricity' GROUP BY 1"))
    # the bills cover January to April (the usage entry's days are billed); the readings fill 2-31 May
    assert sources == {"bill": 120, "meter_readings": 30}
    assert conn.execute("SELECT SUM(quantity) FROM daily_usage WHERE source = 'meter_readings'").fetchone()[0] == 300
    for private in ("M-1", "D-1", PASSWORD):
        assert private not in out

    assert hera(data, "portal", "sync") == 0
    assert "  readings: 3 meter reading(s) (0 new), 1 usage entry (0 new)" in capsys.readouterr().out


def test_dry_run_reads_readings_but_stores_nothing(hera_portal, conn, data, tmp_path, capsys):
    """A dry run counts the readings and stores none."""
    import_by_hand(conn, data, tmp_path)
    readings_portal(hera_portal)
    assert hera(data, "portal", "sync", "--dry-run") == 0
    assert "readings: 3 meter reading(s), 1 usage entry listed (not stored in a dry run)" in capsys.readouterr().out
    assert conn.execute("SELECT COUNT(*) FROM meter_readings").fetchone()[0] == 0


def test_no_readings_reads_none(hera_portal, conn, data, tmp_path, capsys):
    """--no-readings asks the portal for no reading and says nothing about them."""
    import_by_hand(conn, data, tmp_path)
    readings_portal(hera_portal)
    assert hera(data, "portal", "sync", "--no-readings") == 0
    assert "readings" not in capsys.readouterr().out
    assert not [p for _, p, _ in hera_portal.calls if "/read/" in p or p.endswith("/usage")]
