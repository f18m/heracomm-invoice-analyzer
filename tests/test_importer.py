"""Importing PDFs into the archive and parsing them. All data is made up."""

import zipfile

from conftest import GAS_PAGE, PDR, POD, legacy_bill, make_pdf
from hera_analyzer.importer import Importer, sha256_of
from hera_analyzer.parsing.electricity import ElectricityParser


def runs(conn):
    """Return the status of each current run, by (file name, parser)."""
    return {
        (r["original_name"], r["parser"]): r["status"]
        for r in conn.execute(
            "SELECT d.original_name, r.parser, r.status FROM v_current_runs r JOIN documents d ON d.id = r.document_id"
        )
    }


def test_import_archives_by_hash_and_records_periods(conn, data, tmp_path):
    """Import archives by hash and records periods."""
    pdf = make_pdf(tmp_path / "in" / "Bolletta Gennaio.pdf", [legacy_bill()])
    report = Importer(conn, data).import_paths([tmp_path / "in"])

    assert report.imported == ["Bolletta Gennaio.pdf"]
    digest = sha256_of(pdf)
    assert data.archive_path_for(digest).read_bytes() == pdf.read_bytes()
    doc = conn.execute("SELECT * FROM documents").fetchone()
    assert (doc["sha256"], doc["original_name"], doc["source"]) == (digest, "Bolletta Gennaio.pdf", "folder")
    period = conn.execute("SELECT * FROM v_electricity_periods").fetchone()
    assert (period["period_start"], period["period_end"], period["days"]) == ("2025-01-01", "2025-02-28", 59)
    assert (period["quantity"], period["f1_kwh"], period["total_eur"]) == (350, 120, 143.85)
    assert (period["supply_code"], period["supply_name"], period["kind"]) == (POD, POD, "usage")
    assert period["issue_date"] == "2025-03-10"
    assert runs(conn) == {
        ("Bolletta Gennaio.pdf", "electricity"): "ok",
        ("Bolletta Gennaio.pdf", "gas"): "not_applicable",
        ("Bolletta Gennaio.pdf", "water"): "not_applicable",
    }


def test_same_content_is_imported_once(conn, data, tmp_path):
    """Same content is imported once."""
    make_pdf(tmp_path / "a" / "one.pdf", [legacy_bill()])
    Importer(conn, data).import_paths([tmp_path / "a"])
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "copy.pdf").write_bytes((tmp_path / "a" / "one.pdf").read_bytes())

    report = Importer(conn, data).import_paths([tmp_path / "a", tmp_path / "b"])
    assert report.imported == []
    assert report.duplicates == ["one.pdf", "copy.pdf"]
    assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1


def test_folders_are_searched_recursively_and_case_insensitively(conn, data, tmp_path):
    """Folders are searched recursively and case insensitively."""
    make_pdf(tmp_path / "in" / "2025" / "a.PDF", [legacy_bill()])
    report = Importer(conn, data).import_paths([tmp_path / "in"])
    assert report.imported == ["a.PDF"]


def test_zip_import_keeps_bare_names(conn, data, tmp_path):
    """ZIP import keeps bare names."""
    make_pdf(tmp_path / "x.pdf", [legacy_bill()])
    with zipfile.ZipFile(tmp_path / "bills.zip", "w") as z:
        z.write(tmp_path / "x.pdf", "../../nested/x.pdf")
    report = Importer(conn, data).import_paths([tmp_path / "bills.zip"])
    assert report.imported == ["x.pdf"]


def test_zip_files_inside_a_folder_are_read_too(conn, data, tmp_path):
    """Read the PDFs of a ZIP file found in a folder, next to loose PDFs; skip a fake .zip."""
    make_pdf(tmp_path / "in" / "loose.pdf", [legacy_bill()])
    make_pdf(tmp_path / "zipped.pdf", [legacy_bill(start="01.03.2025", end="30.04.2025", issued="12.05.2025")])
    (tmp_path / "in" / "old").mkdir()
    with zipfile.ZipFile(tmp_path / "in" / "old" / "portal.ZIP", "w") as z:
        z.write(tmp_path / "zipped.pdf", "zipped.pdf")
        z.write(tmp_path / "in" / "loose.pdf", "copy-of-loose.pdf")
    (tmp_path / "in" / "notes.zip").write_text("not a zip file")
    report = Importer(conn, data).import_paths([tmp_path / "in"])
    assert sorted(report.imported) == ["loose.pdf", "zipped.pdf"]
    assert report.duplicates == ["copy-of-loose.pdf"]


def test_statuses_for_partial_unrelated_and_broken_files(conn, data, tmp_path):
    """Record partial, not-applicable and failed runs for such files."""
    make_pdf(tmp_path / "in" / "partial.pdf", [legacy_bill(oneri=None)])
    make_pdf(tmp_path / "in" / "gas.pdf", [GAS_PAGE])
    (tmp_path / "in" / "broken.pdf").write_bytes(b"%PDF-1.4 not really")
    report = Importer(conn, data).import_paths([tmp_path / "in"])

    assert runs(conn) == {
        ("partial.pdf", "electricity"): "partial",
        ("partial.pdf", "gas"): "not_applicable",
        ("partial.pdf", "water"): "not_applicable",
        ("gas.pdf", "electricity"): "not_applicable",
        ("gas.pdf", "gas"): "ok",
        ("gas.pdf", "water"): "not_applicable",
        ("broken.pdf", "electricity"): "failed",
        ("broken.pdf", "gas"): "failed",
        ("broken.pdf", "water"): "failed",
    }
    by_name = {(o.document, o.parser): o for o in report.runs}
    assert "oneri_di_sistema_eur" in by_name["partial.pdf", "electricity"].message
    assert by_name["broken.pdf", "gas"].message.startswith("cannot read PDF")


def test_reparse_adds_a_run_and_the_latest_one_counts(conn, data, tmp_path, monkeypatch):
    """Reparse adds a run and the latest one counts."""
    make_pdf(tmp_path / "in" / "a.pdf", [legacy_bill()])
    Importer(conn, data).import_paths([tmp_path / "in"])
    assert Importer(conn, data).reparse() == []  # nothing read by an older parser version

    monkeypatch.setattr(ElectricityParser, "version", ElectricityParser.version + 1)
    outcomes = Importer(conn, data).reparse()
    assert [(o.parser, o.status) for o in outcomes] == [("electricity", "ok")]
    assert (
        conn.execute("SELECT COUNT(*) FROM extraction_runs").fetchone()[0] == 4
    )  # electricity twice, gas and water once
    # periods of the superseded run stay in the table but not in the views
    assert conn.execute("SELECT COUNT(*) FROM billing_periods").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM v_periods").fetchone()[0] == 1


def test_combined_bill_yields_one_period_per_supply(conn, data, tmp_path):
    """Combined bill yields one period per supply."""
    make_pdf(tmp_path / "in" / "both.pdf", ["Sintesi\n", GAS_PAGE, legacy_bill()])
    Importer(conn, data).import_paths([tmp_path / "in"])
    periods = {(r["utility"], r["supply_code"], r["quantity"]) for r in conn.execute("SELECT * FROM v_periods")}
    assert periods == {("electricity", POD, 350), ("gas", PDR, 80)}
    assert conn.execute("SELECT COUNT(*) FROM supplies").fetchone()[0] == 2


def test_supplies_are_reused_across_documents(conn, data, tmp_path):
    """Supplies are reused across documents."""
    make_pdf(tmp_path / "in" / "a.pdf", [legacy_bill()])
    make_pdf(tmp_path / "in" / "b.pdf", [legacy_bill(start="01.03.2025", end="30.04.2025")])
    Importer(conn, data).import_paths([tmp_path / "in"])
    assert [tuple(r) for r in conn.execute("SELECT code, periods FROM v_supplies")] == [(POD, 2)]
