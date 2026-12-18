"""The `hera` command."""
from __future__ import annotations

import argparse
import getpass
import json
import sys
from datetime import date
from pathlib import Path

from hera_analyzer import __version__, portal, sync
from hera_analyzer.analysis import rebuild_daily_usage
from hera_analyzer.checks import Finding, run_checks
from hera_analyzer.config import DataDir
from hera_analyzer.db import connect
from hera_analyzer.export import EXPORTS, SOURCES, export_csv, export_pdfs
from hera_analyzer.importer import RunOutcome, import_paths, reparse
from hera_analyzer.parsing import extract_pages
from hera_analyzer.report import write_report

STATUS_MARK = {"ok": "ok     ", "partial": "PARTIAL", "not_applicable": "skipped", "failed": "FAILED "}
SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}
UTILITIES = ["electricity", "gas", "water"]


def _print_runs(outcomes: list[RunOutcome]) -> None:
    """One line per run, leaving out parsers that found nothing in a document another
    parser did read (an electricity-only PDF has no gas bill)."""
    found = {o.document_id for o in outcomes if o.status != "not_applicable"}
    for o in outcomes:
        if o.status == "not_applicable" and o.document_id in found:
            continue
        detail = f" - {o.message}" if o.message else ""
        print(f"  {STATUS_MARK[o.status]} {o.document} ({o.parser}): {o.periods} period(s){detail}")


def _print_findings(findings: list[Finding], verbose: bool) -> None:
    shown = [f for f in findings if verbose or f.severity != "info"]
    for f in sorted(shown, key=lambda f: (SEVERITY_ORDER[f.severity], f.check_name)):
        print(f"  {f.severity.upper():7} [{f.check_name}] {f.message}")
    counts = {s: sum(f.severity == s for f in findings) for s in SEVERITY_ORDER}
    hidden = "" if verbose or not counts["info"] else " (use -v to see info)"
    print(f"Checks: {counts['error']} error(s), {counts['warning']} warning(s), {counts['info']} info{hidden}")


def _refresh(conn) -> list[Finding]:
    """Derived data and checks, after anything that changes periods."""
    rebuild_daily_usage(conn)
    return run_checks(conn)


def cmd_import(args, data: DataDir) -> int:
    conn = connect(data.db_path)
    report = import_paths(conn, data, [Path(p) for p in args.paths])
    _print_runs(report.runs)
    print(f"Imported {len(report.imported)} new PDF(s), skipped {len(report.duplicates)} already imported.")
    findings = _refresh(conn)
    _print_findings(findings, args.verbose)
    return 0


def cmd_reparse(args, data: DataDir) -> int:
    conn = connect(data.db_path)
    outcomes = reparse(conn, data, everything=args.all)
    _print_runs(outcomes)
    print(f"Parsed {len(outcomes)} document(s) again.")
    _print_findings(_refresh(conn), args.verbose)
    return 0


def cmd_check(args, data: DataDir) -> int:
    conn = connect(data.db_path)
    findings = _refresh(conn)
    _print_findings(findings, args.verbose)
    return 1 if any(f.severity == "error" for f in findings) else 0


def cmd_list(args, data: DataDir) -> int:
    conn = connect(data.db_path)
    rows = conn.execute(
        "SELECT p.*, c.period_id IS NOT NULL AS cancelled FROM v_periods p"
        " LEFT JOIN v_cancelled_periods c ON c.period_id = p.period_id"
        " WHERE (? IS NULL OR utility = ?) AND (? IS NULL OR supply_code = ? OR supply_name = ?)"
        " ORDER BY utility, supply_name, period_start",
        (args.utility, args.utility, args.supply, args.supply, args.supply),
    ).fetchall()
    if not rows:
        print("No billed periods found. Run `hera import <folder>`.")
        return 0
    width = max(len("supply"), *(len(r["supply_name"]) for r in rows)) + 2
    print(f"{'utility':<12}{'supply':<{width}}{'from':<12}{'to':<12}{'days':>5}{'quantity':>14}{'total EUR':>11}  document")
    for r in rows:
        if r["kind"] == "adjustment":
            quantity = "adjustment"
        else:
            quantity = f"{r['quantity']:g} {r['unit']}" if r["quantity"] is not None else "-"
        total = f"{r['total_eur']:.2f}" if r["total_eur"] is not None else "-"
        print(f"{r['utility']:<12}{r['supply_name']:<{width}}{r['period_start']:<12}{r['period_end']:<12}"
              f"{r['days']:>5}{quantity:>14}{total:>11}  {r['original_name']}"
              f"{'  (cancelled by Hera, not counted)' if r['cancelled'] else ''}")
    return 0


def cmd_supplies(args, data: DataDir) -> int:
    conn = connect(data.db_path)
    if args.action == "label":
        with conn:
            changed = conn.execute("UPDATE supplies SET label = ? WHERE code = ? OR label = ?",
                                   (args.label or None, args.supply, args.supply)).rowcount
        if not changed:
            print(f"error: no supply with code or label {args.supply!r}", file=sys.stderr)
            return 2
    # supplies left without periods (e.g. "unidentified" ones after a reparse) are not shown
    rows = conn.execute("SELECT * FROM v_supplies WHERE periods > 0 ORDER BY utility, name").fetchall()
    if not rows:
        print("No supplies yet. Run `hera import <folder>`.")
        return 0
    print(f"{'utility':<12}{'code':<18}{'label':<24}{'from':<12}{'to':<12}{'periods':>7}")
    for r in rows:
        print(f"{r['utility']:<12}{r['code'] or '(unidentified)':<18}{r['label'] or '-':<24}"
              f"{r['first_day'] or '-':<12}{r['last_day'] or '-':<12}{r['periods']:>7}")
    return 0


def cmd_report(args, data: DataDir) -> int:
    conn = connect(data.db_path)
    rebuild_daily_usage(conn)
    out_dir = Path(args.out) if args.out else data.root / "report"
    written = write_report(conn, out_dir, args.utility, args.supply)
    for path in written:
        print(f"Wrote {path}")
    if not written:
        print("No supply with billed consumption matches; nothing written.")
    return 0


def cmd_export(args, data: DataDir) -> int:
    if args.format == "pdfs":
        return _export_pdfs(args, data)
    if args.what is None:
        print(f"error: say what to export: {', '.join(sorted(EXPORTS))}", file=sys.stderr)
        return 2
    conn = connect(data.db_path)
    rebuild_daily_usage(conn)
    if args.out == "-":
        export_csv(conn, args.what, None)
        return 0
    out = Path(args.out) if args.out else Path(f"{args.what}.csv")
    rows = export_csv(conn, args.what, out)
    print(f"Wrote {rows} row(s) to {out}")
    return 0


def _export_pdfs(args, data: DataDir) -> int:
    if args.what is not None:
        print("error: `hera export pdfs` takes no table name; use --source to choose the bills", file=sys.stderr)
        return 2
    if not args.out or args.out == "-":
        print("error: `hera export pdfs` needs --out DIR", file=sys.stderr)
        return 2
    conn = connect(data.db_path)
    result = export_pdfs(conn, data.root, Path(args.out), args.source)
    print(f"Copied {len(result.copied)} PDF(s) to {args.out}; {len(result.unchanged)} already there.")
    for path in result.missing:
        print(f"warning: {path} is missing from the archive", file=sys.stderr)
    return 1 if result.missing else 0


def cmd_dump_text(args, data: DataDir) -> int:
    """Print a PDF's text, page by page: what the parsers see. Useful to write a parser
    for a new bill layout. The output contains personal data."""
    for number, text in enumerate(extract_pages(Path(args.pdf)), start=1):
        print(f"===== page {number} =====")
        print(text)
    return 0


def _mask_email(email: str) -> str:
    name, _, domain = email.partition("@")
    return f"{name[:1]}***@{domain}" if domain else "***"


def _shape(value):
    """A record's structure without its values: field names and value types."""
    if isinstance(value, dict):
        return {k: _shape(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_shape(value[0])] if value else []
    if isinstance(value, str):
        if value.isdigit():
            return "str:digits"
        return "str:date" if portal._to_date(value) and value[:4].isdigit() else "str"
    return "null" if value is None else type(value).__name__


def _portal_accounts(args, data: DataDir) -> list[portal.Account]:
    """The accounts to use: <data-dir>/portal.toml, else HERA_EMAIL and HERA_PASSWORD (asked
    for in a terminal). --account picks one. Raises ValueError with what is wrong."""
    config = data.root / portal.CONFIG_NAME
    if config.exists():
        accounts = portal.load_accounts(config)
    else:
        interactive = sys.stdin.isatty()
        accounts = [portal.Account("default", portal.credentials_from_env(
            prompt=input if interactive else None, prompt_secret=getpass.getpass if interactive else None))]
    if args.account:
        accounts = [a for a in accounts if a.name == args.account]
        if not accounts:
            raise ValueError(f"no account named {args.account!r}"
                             + ("" if config.exists() else f" (no {config})"))
    return accounts


def _portal_failure(exc: portal.PortalError) -> int:
    sys.stdout.flush()  # keep the progress lines before the failure
    print(f"  FAILED  {exc}", file=sys.stderr)
    return 3 if isinstance(exc, portal.LoginRejected) else 4


def cmd_portal_login_check(args, data: DataDir) -> int:
    """Sign in to Hera's portal and read the bill list, without changing anything. Prints
    counts and dates only: no names, addresses, codes or tokens."""
    try:
        accounts = _portal_accounts(args, data)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    worst = 0
    for account in accounts:
        worst = max(worst, _login_check(args, account))
    if worst == 0:
        print("Login check passed.")
    return worst


def _login_check(args, account: portal.Account) -> int:
    client = portal.PortalClient()
    print(f"Signing in to Hera Servizi Online as {_mask_email(account.credentials.email)} (account {account.name})")
    try:
        client.login(account.credentials)
        validity = f" (token valid {client.expires_in // 60} min)" if client.expires_in else ""
        print(f"  ok      login{validity}")
        client.user()
        print("  ok      account")
        profiles = client.profiles()
        print(f"  ok      profiles: {len(profiles)} customer profile(s)")
        newest: tuple[str, portal.Bill] | None = None
        shapes = {}
        for number, profile in enumerate(profiles, start=1):
            profile_id = str(profile.get("id", ""))
            bills, raw = client.bills(profile_id, since=args.since)
            dates = sorted(b.issued for b in bills if b.issued)
            services = sorted({s for b in bills for s in b.services})
            span = f", issued {dates[0]} .. {dates[-1]}" if dates else ""
            kinds = f"; {', '.join(services)}" if services else ""
            print(f"  ok      bills of profile {number}: {len(bills)}{span}{kinds}")
            for bill in bills:
                if bill.issued and (newest is None or bill.issued > newest[1].issued):
                    newest = (profile_id, bill)
            shapes.setdefault("profile", _shape(profile))
            if bills:
                shapes.setdefault("bill", _shape(bills[0].raw))
            shapes.setdefault("bill list (without items)", _shape({k: v for k, v in raw.items() if k != "list"}))
        if args.pdf:
            if newest is None:
                print("  -       bill PDF: no bill to download")
            else:
                content, suggested = client.bill_pdf(*newest)
                out_dir = Path(args.pdf)
                out_dir.mkdir(parents=True, exist_ok=True)
                target = out_dir / f"hera_{newest[1].issued.isoformat()}.pdf"
                target.write_bytes(content)
                named = f", portal name {suggested!r}" if suggested else ""
                print(f"  ok      bill PDF: newest bill ({newest[1].issued}) saved to {target}, "
                      f"{len(content) // 1024} KB{named}")
    except portal.PortalError as exc:
        return _portal_failure(exc)
    if args.fields:
        print("Field structure (names and types only, no values):")
        print(json.dumps(shapes, indent=2))
    return 0


SYNC_ACTIONS = [
    ("out_of_scope", "not read by this program (waste/TARI, other)"),
    ("known", "already in the archive"),
    ("matched", "found among the imported bills"),
    ("download", "to download"),
    ("downloaded", "downloaded and imported"),
    ("unavailable", "no PDF offered by the portal"),
    ("failed", "download failed (tried again next time)"),
]


def _services(services) -> str:
    return ", ".join(services) or "no service listed"


def cmd_portal_sync(args, data: DataDir) -> int:
    """Download the portal's new bills into the archive and import them."""
    try:
        accounts = _portal_accounts(args, data)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    conn = connect(data.db_path)
    worst, runs = 0, []

    def downloaded(d: sync.Download) -> None:
        when = d.issued or "undated"
        if d.periods is None:
            print(f"    FAILED  {when} {_services(d.services)}: {d.message}")
        elif d.message:
            print(f"    ok      {when} {_services(d.services)}: {d.message}")
        else:
            print(f"    ok      {when} {_services(d.services)}: {d.periods} period(s)")

    for account in accounts:
        print(f"Account {account.name} ({_mask_email(account.credentials.email)})")
        try:
            report = sync.sync_account(conn, data, portal.PortalClient(), account, dry_run=args.dry_run,
                                       on_download=downloaded)
        except portal.PortalError as exc:
            worst = max(worst, _portal_failure(exc))
            continue
        span = f", issued {report.first_issued} .. {report.last_issued}" if report.first_issued else ""
        print(f"  {report.profiles} customer profile(s), {report.listed} bill(s) listed{span}")
        for action, label in SYNC_ACTIONS:
            if report.actions[action]:
                print(f"  {report.actions[action]:>4}  {label}")
        for planned in sorted(report.planned, key=lambda d: d.issued or date.min):
            print(f"        would download {planned.issued or 'undated'} {_services(planned.services)}"
                  f" ({planned.message})")
        if args.dry_run:
            print(f"  imported bills usable for matching: {report.matchable_documents} of "
                  f"{report.imported_documents}")
            if report.matchable_documents < report.imported_documents:
                print("  (the others have no POD/PDR or issue date: run `hera reparse` if `hera check` "
                      "says documents were read by an older parser)")
        if report.cancelled:
            states = ", ".join(f"{n} {state}" for state, n in sorted(report.cancelled.items()))
            print(f"  cancelled by Hera: {states} (not counted)")
        if report.actions["failed"]:
            worst = max(worst, 4)
        runs.extend(report.runs)
    if args.dry_run:
        print("Dry run: nothing downloaded or recorded.")
        return worst
    if runs:
        _print_runs(runs)
    _print_findings(_refresh(conn), args.verbose)
    return worst


def _iso_date(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {text!r}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hera", description="Archive and analyse Hera utility bills.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--data-dir", help="data folder (database and PDF archive); default $HERA_DATA_DIR or ./data")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name, func, help_text):
        p = sub.add_parser(name, help=help_text, description=help_text)
        p.set_defaults(func=func)
        return p

    p = add("import", cmd_import, "Import bill PDFs (files, folders searched recursively, or ZIP files).")
    p.add_argument("paths", nargs="+")
    p.add_argument("-v", "--verbose", action="store_true", help="also show info-level check findings")

    p = add("reparse", cmd_reparse, "Parse archived PDFs again with the current parsers.")
    p.add_argument("--all", action="store_true", help="every document, not only those read by an older parser")
    p.add_argument("-v", "--verbose", action="store_true", help="also show info-level check findings")

    p = add("check", cmd_check, "Run the consistency checks. Exit code 1 if any error is found.")
    p.add_argument("-v", "--verbose", action="store_true", help="also show info-level findings")

    p = add("list", cmd_list, "List the billed periods.")
    p.add_argument("--utility", choices=UTILITIES)
    p.add_argument("--supply", help="only this supply (POD/PDR code or label)")

    p = add("supplies", cmd_supplies, "List the supplies (meter points), or label one.")
    p.set_defaults(action="list")
    actions = p.add_subparsers(dest="action")
    actions.add_parser("list", help="list the supplies (default)")
    label = actions.add_parser("label", help="give a supply a name, shown instead of its code")
    label.add_argument("supply", help="POD/PDR code or current label")
    label.add_argument("label", help="new label; empty to remove it")

    p = add("report", cmd_report, "Write the weekly and yearly HTML pages of each supply.")
    p.add_argument("--out", help="output folder (default: <data-dir>/report); one subfolder per supply")
    p.add_argument("--utility", choices=UTILITIES, help="only this utility's supplies")
    p.add_argument("--supply", help="only this supply (POD/PDR code or label)")

    p = add("export", cmd_export, "Export data to CSV, or copy the archived PDFs with readable names.")
    p.add_argument("format", choices=["csv", "pdfs"],
                   help="csv: one view as a CSV file; pdfs: every archived bill, named like "
                        "2025-03-10_electricity-gas.pdf (issue date, utilities, supply labels)")
    p.add_argument("what", nargs="?", choices=sorted(EXPORTS), help="csv only: the view to export")
    p.add_argument("--out", help="csv: output file (default: <what>.csv), - for standard output; "
                                 "pdfs: the folder to copy into (needed)")
    p.add_argument("--source", choices=SOURCES, default="all",
                   help="pdfs only: all bills (default), those downloaded from the portal, or those imported from files")

    p = add("portal", None, "Hera's Servizi Online portal: accounts in <data-dir>/portal.toml, "
                            "else HERA_EMAIL and HERA_PASSWORD.")
    portal_sub = p.add_subparsers(dest="portal_command", required=True)
    check = portal_sub.add_parser(
        "login-check", help="sign in and read the bill list, changing nothing",
        description="Sign in to Hera's Servizi Online portal and read the bill list, changing nothing. "
                    "Accounts come from <data-dir>/portal.toml, else HERA_EMAIL and HERA_PASSWORD (or "
                    "HERA_PASSWORD_FILE), asked for when not set and this is a terminal. The output holds "
                    "counts and dates only. Exit code 3 if a login is refused, 4 if the portal fails.")
    check.set_defaults(func=cmd_portal_login_check)
    check.add_argument("--account", help="only this account (its name in portal.toml)")
    check.add_argument("--since", type=_iso_date, help="ask for bills issued since this date (YYYY-MM-DD); "
                       "default: what the portal returns without a date filter")
    check.add_argument("--fields", action="store_true",
                       help="also print the field names and types of the portal's records (no values)")
    check.add_argument("--pdf", metavar="DIR", help="also download the newest bill's PDF into DIR")

    sync_p = portal_sub.add_parser(
        "sync", help="download the portal's new bills and import them",
        description="Sign in to every account, list its bills, download those not in the archive yet "
                    "(electricity, gas and water; waste/TARI and other services are skipped) and import "
                    "them. Bills already imported from files are recognised by POD/PDR and issue date and "
                    "not downloaded again. Bills Hera cancelled are kept but not counted. Exit code 3 if "
                    "a login is refused, 4 if the portal or a download fails.")
    sync_p.set_defaults(func=cmd_portal_sync)
    sync_p.add_argument("--account", help="only this account (its name in portal.toml)")
    sync_p.add_argument("--dry-run", action="store_true", help="say what would be downloaded; change nothing")
    sync_p.add_argument("-v", "--verbose", action="store_true", help="also show info-level check findings")

    p = add("dump-text", cmd_dump_text, "Print the text the parsers see in a PDF (contains personal data).")
    p.add_argument("pdf")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    data = DataDir.resolve(args.data_dir)
    try:
        return args.func(args, data)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
