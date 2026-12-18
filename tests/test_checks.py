from datetime import date

from conftest import flat_bill, import_bills, legacy_bill, make_pdf

from hera_analyzer.checks import run_checks
from hera_analyzer.importer import import_paths


def found(conn):
    return {(f.check_name, f.severity) for f in run_checks(conn)}


def test_clean_data_has_no_findings(conn, data, tmp_path):
    import_bills(conn, data, tmp_path / "in", [flat_bill(date(2025, 1, 1), date(2025, 2, 28)),
                                               flat_bill(date(2025, 3, 1), date(2025, 4, 30))])
    assert run_checks(conn) == []


def test_gap_between_periods(conn, data, tmp_path):
    import_bills(conn, data, tmp_path / "in", [flat_bill(date(2025, 1, 1), date(2025, 1, 31)),
                                               flat_bill(date(2025, 3, 1), date(2025, 3, 31))])
    (finding,) = run_checks(conn)
    assert (finding.check_name, finding.severity) == ("period_gap", "warning")
    assert "2025-02-01..2025-02-28" in finding.message


def test_overlap_is_info(conn, data, tmp_path):
    import_bills(conn, data, tmp_path / "in", [flat_bill(date(2025, 1, 1), date(2025, 2, 28)),
                                               flat_bill(date(2025, 2, 1), date(2025, 3, 31))])
    assert found(conn) == {("period_overlap", "info")}


def test_bands_not_adding_up(conn, data, tmp_path):
    import_bills(conn, data, tmp_path / "in", [legacy_bill(f1="100", f23="100", total_kwh="350")])
    assert ("kwh_bands_sum", "warning") in found(conn)


def test_implausible_unit_price(conn, data, tmp_path):
    # 350 kWh for 1.438,50 EUR: a misread decimal separator
    import_bills(conn, data, tmp_path / "in", [legacy_bill(totale="1.438,50")])
    assert ("unit_price", "warning") in found(conn)


def test_parse_outcomes(conn, data, tmp_path):
    make_pdf(tmp_path / "in" / "partial.pdf", [legacy_bill(oneri=None)])
    (tmp_path / "in" / "broken.pdf").write_bytes(b"not a pdf")
    import_paths(conn, data, [tmp_path / "in"])
    assert {("parse_partial", "warning"), ("parse_failed", "error")} <= found(conn)


def test_results_are_stored_and_replaced(conn, data, tmp_path):
    import_bills(conn, data, tmp_path / "in", [legacy_bill(f1="1", f23="1")])
    run_checks(conn)
    run_checks(conn)
    assert conn.execute("SELECT COUNT(*) FROM check_results").fetchone()[0] == 1
