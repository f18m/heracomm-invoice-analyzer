import zipfile

from conftest import GAS_PAGE, legacy_bill, make_pdf

from hera_analyzer.importer import import_paths, reparse, sha256_of
from hera_analyzer.parsing.electricity import ElectricityParser


def runs(conn):
    return {r["original_name"]: r["status"] for r in conn.execute(
        "SELECT d.original_name, r.status FROM v_current_runs r JOIN documents d ON d.id = r.document_id")}


def test_import_archives_by_hash_and_records_periods(conn, data, tmp_path):
    pdf = make_pdf(tmp_path / "in" / "Bolletta Gennaio.pdf", [legacy_bill()])
    report = import_paths(conn, data, [tmp_path / "in"])

    assert report.imported == ["Bolletta Gennaio.pdf"]
    digest = sha256_of(pdf)
    assert data.archive_path_for(digest).read_bytes() == pdf.read_bytes()
    doc = conn.execute("SELECT * FROM documents").fetchone()
    assert (doc["sha256"], doc["original_name"], doc["source"]) == (digest, "Bolletta Gennaio.pdf", "folder")
    period = conn.execute("SELECT * FROM v_electricity_periods").fetchone()
    assert (period["period_start"], period["period_end"], period["days"]) == ("2025-01-01", "2025-02-28", 59)
    assert (period["quantity"], period["f1_kwh"], period["total_eur"]) == (350, 120, 143.85)
    assert runs(conn) == {"Bolletta Gennaio.pdf": "ok"}


def test_same_content_is_imported_once(conn, data, tmp_path):
    make_pdf(tmp_path / "a" / "one.pdf", [legacy_bill()])
    import_paths(conn, data, [tmp_path / "a"])
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "copy.pdf").write_bytes((tmp_path / "a" / "one.pdf").read_bytes())

    report = import_paths(conn, data, [tmp_path / "a", tmp_path / "b"])
    assert report.imported == []
    assert report.duplicates == ["one.pdf", "copy.pdf"]
    assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1


def test_folders_are_searched_recursively_and_case_insensitively(conn, data, tmp_path):
    make_pdf(tmp_path / "in" / "2025" / "a.PDF", [legacy_bill()])
    report = import_paths(conn, data, [tmp_path / "in"])
    assert report.imported == ["a.PDF"]


def test_zip_import_keeps_bare_names(conn, data, tmp_path):
    make_pdf(tmp_path / "x.pdf", [legacy_bill()])
    with zipfile.ZipFile(tmp_path / "bills.zip", "w") as z:
        z.write(tmp_path / "x.pdf", "../../nested/x.pdf")
    report = import_paths(conn, data, [tmp_path / "bills.zip"])
    assert report.imported == ["x.pdf"]


def test_statuses_for_partial_unrelated_and_broken_files(conn, data, tmp_path):
    make_pdf(tmp_path / "in" / "partial.pdf", [legacy_bill(oneri=None)])
    make_pdf(tmp_path / "in" / "gas.pdf", [GAS_PAGE])
    (tmp_path / "in" / "broken.pdf").write_bytes(b"%PDF-1.4 not really")
    report = import_paths(conn, data, [tmp_path / "in"])

    assert runs(conn) == {"partial.pdf": "partial", "gas.pdf": "not_applicable", "broken.pdf": "failed"}
    by_name = {o.document: o for o in report.runs}
    assert "oneri_di_sistema_eur" in by_name["partial.pdf"].message
    assert by_name["broken.pdf"].message.startswith("cannot read PDF")


def test_reparse_adds_a_run_and_the_latest_one_counts(conn, data, tmp_path, monkeypatch):
    make_pdf(tmp_path / "in" / "a.pdf", [legacy_bill()])
    import_paths(conn, data, [tmp_path / "in"])
    assert reparse(conn, data) == []  # nothing read by an older parser version

    monkeypatch.setattr(ElectricityParser, "version", ElectricityParser.version + 1)
    outcomes = reparse(conn, data)
    assert [o.status for o in outcomes] == ["ok"]
    assert conn.execute("SELECT COUNT(*) FROM extraction_runs").fetchone()[0] == 2
    # periods of the superseded run stay in the table but not in the views
    assert conn.execute("SELECT COUNT(*) FROM billing_periods").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM v_periods").fetchone()[0] == 1
