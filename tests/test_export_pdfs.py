"""`hera export pdfs`: the archived bills copied out with readable names. All data is made up."""

from datetime import date

from conftest import GAS_PAGE, PDR, POD, legacy_bill, make_pdf
from hera_analyzer.export import PdfExporter
from hera_analyzer.importer import Importer
from test_sync import EMAIL, bundle, hera, hera_portal, import_by_hand  # noqa: F401 (hera_portal is a fixture)


def names(out):
    """Return the sorted file names in a folder."""
    return sorted(p.name for p in out.iterdir())


def test_names_say_date_and_utilities_never_codes(conn, data, tmp_path, capsys):
    """Name exported PDFs by date and utilities, never by supply code."""
    make_pdf(tmp_path / "in" / "Fattura 123.pdf", [legacy_bill(), GAS_PAGE])
    make_pdf(tmp_path / "in" / "b.pdf", [legacy_bill(start="01.03.2025", end="30.04.2025", issued="12.05.2025")])
    make_pdf(tmp_path / "in" / "copy.pdf", ["Copia conforme\n", legacy_bill(), GAS_PAGE])  # same date and utilities
    Importer(conn, data).import_paths([tmp_path / "in"])

    out = tmp_path / "out"
    assert hera(data, "export", "pdfs", "--out", str(out)) == 0
    assert names(out) == [
        "2025-03-10_electricity-gas.pdf",
        "2025-03-10_electricity-gas_2.pdf",
        "2025-05-12_electricity.pdf",
    ]
    assert "Copied 3 PDF(s)" in capsys.readouterr().out
    assert not any(POD in n or PDR in n for n in names(out))
    archived = {
        r[0]: (data.root / r[1]).read_bytes() for r in conn.execute("SELECT original_name, archive_path FROM documents")
    }
    assert (out / "2025-03-10_electricity-gas.pdf").read_bytes() == archived["Fattura 123.pdf"]


def test_labels_go_in_the_name(conn, data, tmp_path):
    """Labels go in the name."""
    import_by_hand(conn, data, tmp_path)
    assert hera(data, "supplies", "label", POD, "Casa Mare") == 0
    assert [p.name for p in PdfExporter(conn, data.root).names()] == ["2025-03-10_electricity-gas_casa-mare.pdf"]


def test_running_again_copies_only_what_is_new_and_overwrites_nothing(conn, data, tmp_path, capsys):
    """Running again copies only what is new and overwrites nothing."""
    import_by_hand(conn, data, tmp_path)
    out = tmp_path / "out"
    assert hera(data, "export", "pdfs", "--out", str(out)) == 0
    assert hera(data, "export", "pdfs", "--out", str(out)) == 0
    assert "Copied 0 PDF(s) to" in capsys.readouterr().out.splitlines()[-1]

    (out / "2025-03-10_electricity-gas.pdf").write_bytes(b"my own notes")  # a different file under that name
    make_pdf(tmp_path / "more" / "b.pdf", [legacy_bill(start="01.03.2025", end="30.04.2025", issued="12.05.2025")])
    Importer(conn, data).import_paths([tmp_path / "more"])
    assert hera(data, "export", "pdfs", "--out", str(out)) == 0
    assert (out / "2025-03-10_electricity-gas.pdf").read_bytes() == b"my own notes"
    assert names(out) == [
        "2025-03-10_electricity-gas.pdf",
        "2025-03-10_electricity-gas_2.pdf",
        "2025-05-12_electricity.pdf",
    ]


def test_portal_bills_without_readable_content_use_the_portal_listing(
    hera_portal,  # noqa: F811 (the fixture imported above)
    conn,
    data,
    tmp_path,
):
    """A water bill (no parser yet) is named from the portal's issue date and services."""
    import_by_hand(conn, data, tmp_path)
    hera_portal.bills[EMAIL]["P-1"] = [
        bundle("500", date(2025, 8, 27), ["WATER", "ENVIRONMENT"], codes=("123456789012345",))
    ]
    hera_portal.pdf("500", ["Servizio idrico integrato\nqualcosa che nessun parser legge\n"])
    assert hera(data, "portal", "sync") == 0

    out = tmp_path / "portal_only"
    assert hera(data, "export", "pdfs", "--out", str(out), "--source", "portal") == 0
    assert names(out) == ["2025-08-27_water-waste.pdf"]
    assert [p.name for p in PdfExporter(conn, data.root).names("folder")] == ["2025-03-10_electricity-gas.pdf"]


def test_a_bill_without_any_date_keeps_its_file_name(conn, data, tmp_path):
    """A bill without any date keeps its file name."""
    make_pdf(tmp_path / "in" / "Scansione 7.pdf", ["nothing a parser reads\n"])
    Importer(conn, data).import_paths([tmp_path / "in"])
    assert [p.name for p in PdfExporter(conn, data.root).names()] == ["undated_scansione-7.pdf"]


def test_a_missing_archive_file_is_reported(conn, data, tmp_path, capsys):
    """A missing archive file is reported."""
    import_by_hand(conn, data, tmp_path)
    for (path,) in conn.execute("SELECT archive_path FROM documents"):
        (data.root / path).unlink()
    assert hera(data, "export", "pdfs", "--out", str(tmp_path / "out")) == 1
    assert "is missing from the archive" in capsys.readouterr().err


def test_usage_errors(data, tmp_path, capsys):
    """Refuse `hera export` without what it needs, with exit code 2."""
    assert hera(data, "export", "pdfs") == 2
    assert hera(data, "export", "pdfs", "weekly", "--out", str(tmp_path)) == 2
    assert hera(data, "export", "csv") == 2
    err = capsys.readouterr().err
    assert "needs --out DIR" in err and "takes no table name" in err and "say what to export" in err
