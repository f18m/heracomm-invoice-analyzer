"""The consistency checks (`hera check`). All data is made up."""

from datetime import date

from conftest import POD_2, flat_bill, gas_bill, import_bills, legacy_bill, make_pdf
from hera_analyzer.checks import Checker
from hera_analyzer.importer import Importer
from hera_analyzer.parsing.gas import GasParser


def found(conn):
    """Run the checks and return what they found, as (check name, severity) pairs."""
    return {(f.check_name, f.severity) for f in Checker(conn).run()}


def test_clean_data_has_no_findings(conn, data, tmp_path):
    """Clean data has no findings."""
    import_bills(
        conn,
        data,
        tmp_path / "in",
        [flat_bill(date(2025, 1, 1), date(2025, 2, 28)), flat_bill(date(2025, 3, 1), date(2025, 4, 30))],
    )
    assert Checker(conn).run() == []


def test_gap_between_periods(conn, data, tmp_path):
    """Warn about days no bill covers between two periods."""
    import_bills(
        conn,
        data,
        tmp_path / "in",
        [flat_bill(date(2025, 1, 1), date(2025, 1, 31)), flat_bill(date(2025, 3, 1), date(2025, 3, 31))],
    )
    (finding,) = Checker(conn).run()
    assert (finding.check_name, finding.severity) == ("period_gap", "warning")
    assert "2025-02-01..2025-02-28" in finding.message


def test_overlap_is_info(conn, data, tmp_path):
    """Report overlapping periods as info only."""
    import_bills(
        conn,
        data,
        tmp_path / "in",
        [flat_bill(date(2025, 1, 1), date(2025, 2, 28)), flat_bill(date(2025, 2, 1), date(2025, 3, 31))],
    )
    assert found(conn) == {("period_overlap", "info")}


def test_bands_not_adding_up(conn, data, tmp_path):
    """Warn when F1 and F2+F3 kWh do not add up to the total."""
    import_bills(conn, data, tmp_path / "in", [legacy_bill(f1="100", f23="100", total_kwh="350")])
    assert ("kwh_bands_sum", "warning") in found(conn)


def test_implausible_unit_price(conn, data, tmp_path):
    # 350 kWh for 1.438,50 EUR: a misread decimal separator
    """Warn about a price per kWh no bill has (a misread decimal separator)."""
    import_bills(conn, data, tmp_path / "in", [legacy_bill(totale="1.438,50")])
    assert ("unit_price", "warning") in found(conn)


def test_parse_outcomes(conn, data, tmp_path):
    """Report partial runs as warnings and failed ones as errors."""
    make_pdf(tmp_path / "in" / "partial.pdf", [legacy_bill(oneri=None)])
    (tmp_path / "in" / "broken.pdf").write_bytes(b"not a pdf")
    Importer(conn, data).import_paths([tmp_path / "in"])
    assert {("parse_partial", "warning"), ("parse_failed", "error")} <= found(conn)


def test_results_are_stored_and_replaced(conn, data, tmp_path):
    """Results are stored and replaced."""
    import_bills(conn, data, tmp_path / "in", [legacy_bill(f1="1", f23="1")])
    Checker(conn).run()
    Checker(conn).run()
    assert conn.execute("SELECT COUNT(*) FROM check_results").fetchone()[0] == 1


def test_gaps_are_per_supply(conn, data, tmp_path):
    # one household's January and another's March: no gap within either supply
    """Gaps are per supply."""
    import_bills(
        conn,
        data,
        tmp_path / "in",
        [flat_bill(date(2025, 1, 1), date(2025, 1, 31)), flat_bill(date(2025, 3, 1), date(2025, 3, 31), pod=POD_2)],
    )
    assert Checker(conn).run() == []


def test_duplicate_bill(conn, data, tmp_path):
    """Warn about a bill imported twice from different files."""
    bill = flat_bill(date(2025, 1, 1), date(2025, 1, 31))
    make_pdf(tmp_path / "in" / "a.pdf", [bill])
    make_pdf(tmp_path / "in" / "b.pdf", ["Copia conforme\n", bill])
    Importer(conn, data).import_paths([tmp_path / "in"])
    assert found(conn) == {("duplicate_bill", "warning")}


def test_document_with_no_bill_is_a_warning(conn, data, tmp_path):
    """Document with no bill is a warning."""
    make_pdf(tmp_path / "in" / "letter.pdf", ["Gentile cliente,\nla informiamo che...\n"])
    Importer(conn, data).import_paths([tmp_path / "in"])
    assert found(conn) == {("parse_nothing_found", "warning")}


def test_parser_that_finds_nothing_in_a_bill_of_another_kind_is_quiet(conn, data, tmp_path):
    """Parser that finds nothing in a bill of another kind is quiet."""
    import_bills(
        conn, data, tmp_path / "in", [legacy_bill(), gas_bill("01.03.2025", "30.04.2025", smc="200", totale="150,00")]
    )
    assert found(conn) == set()


def test_unit_price_is_not_checked_on_tiny_consumption(conn, data, tmp_path):
    # 3 Smc in a summer month: fixed charges make 6 EUR/Smc, which is fine
    """Unit price is not checked on tiny consumption."""
    import_bills(conn, data, tmp_path / "in", [gas_bill("01.07.2025", "31.07.2025", smc="3", totale="18,00")])
    assert ("unit_price", "warning") not in found(conn)


def test_documents_read_by_an_older_parser(conn, data, tmp_path, monkeypatch):
    """Ask for `hera reparse` when a parser is newer than the runs."""
    import_bills(conn, data, tmp_path / "in", [legacy_bill()])
    monkeypatch.setattr(GasParser, "version", GasParser.version + 1)
    findings = Checker(conn).run()
    assert {(f.check_name, f.severity) for f in findings} == {("parser_outdated", "warning")}
    assert "hera reparse" in findings[0].message
