"""The repairs of `hera check --fix`. All data is made up."""

from datetime import date

import pytest

from conftest import flat_bill, gas_bill, legacy_bill, make_pdf
from hera_analyzer.analysis import DailyUsage
from hera_analyzer.checks import Checker
from hera_analyzer.cli import main
from hera_analyzer.fixes import Fixer
from hera_analyzer.importer import Importer
from hera_analyzer.parsing.gas import GasParser

JANUARY = flat_bill(date(2025, 1, 1), date(2025, 1, 31))


def add(conn, data, tmp_path, **pages):
    """Import one PDF per keyword (its name), in order, from a folder of its own."""
    for name, text in pages.items():
        make_pdf(tmp_path / "in" / f"{name}.pdf", text)
        Importer(conn, data).import_paths([tmp_path / "in" / f"{name}.pdf"])


def names(conn):
    """Return the names of the documents in the archive."""
    return [r[0] for r in conn.execute("SELECT original_name FROM documents ORDER BY id")]


def link_to_portal(conn, name, reference):
    """Link a document to a made-up bill of the portal."""
    with conn:
        conn.execute(
            "INSERT INTO portal_bills (account, profile_id, bill_id_refs, status, document_id, first_seen, last_seen)"
            " SELECT 'casa', 'p', ?, 'downloaded', id, '', '' FROM documents WHERE original_name = ?",
            (reference, name),
        )


def usage(conn):
    """Return the total usage, after rebuilding the daily figures."""
    DailyUsage(conn).rebuild()
    return conn.execute("SELECT SUM(quantity) FROM daily_usage").fetchone()[0]


def test_the_later_copy_is_removed_and_its_pdf_set_aside(conn, data, tmp_path):
    """Keep the first copy of a bill, move the other's PDF to removed/, and change no total."""
    add(conn, data, tmp_path, a=[JANUARY], b=["Copia conforme\n", JANUARY])
    before = usage(conn)
    removed_pdf = data.root / conn.execute("SELECT archive_path FROM documents WHERE id = 2").fetchone()[0]

    report = Fixer(conn, data).run()

    assert report.left == [] and len(report.fixed) == 1
    assert "duplicate_bill: removed b.pdf, a copy of a.pdf" in report.fixed[0]
    assert names(conn) == ["a.pdf"] and usage(conn) == before
    assert not removed_pdf.exists() and (data.removed_dir / removed_pdf.name).is_file()
    assert Checker(conn).run() == []
    assert Fixer(conn, data).run().fixed == []  # nothing more to do


def test_a_removed_copy_is_not_imported_again(conn, data, tmp_path):
    """Take a removed copy still in the inbox as already imported, under the copy that stayed."""
    add(conn, data, tmp_path, a=[JANUARY], b=["Copia conforme\n", JANUARY])
    Fixer(conn, data).run()
    report = Importer(conn, data).import_paths([tmp_path / "in"])
    assert report.imported == [] and len(report.duplicates) == 2
    assert Importer(conn, data).import_file(tmp_path / "in" / "b.pdf") == (1, None)

    with conn:
        conn.execute("DELETE FROM documents")  # the copy that stayed is gone: the other is wanted again
    assert Importer(conn, data).import_paths([tmp_path / "in" / "b.pdf"]).imported == ["b.pdf"]


def test_the_portal_bill_moves_to_the_copy_that_stays(conn, data, tmp_path):
    """Link the portal's bill to the kept copy, so that the next sync does not download it again."""
    add(conn, data, tmp_path, a=[JANUARY], b=["Copia conforme\n", JANUARY])
    link_to_portal(conn, "b.pdf", "1")
    assert len(Fixer(conn, data).run().fixed) == 1
    assert conn.execute("SELECT document_id FROM portal_bills").fetchone()[0] == 1


@pytest.mark.parametrize(
    ("copy", "why"),
    [
        ([JANUARY, gas_bill()], "it also bills periods that no other file has"),
        ([JANUARY.replace("10.03.2025", "11.04.2025")], "different issue dates"),
        ([JANUARY, gas_bill().replace("Consumo fatturato", "Consumo")], "part of it could not be read"),
        ([JANUARY, "Bolletta gas\nPeriodo: dal 01.01.2025 al 32.01.2025\n"], "part of it could not be read"),
    ],
)
def test_a_copy_that_may_hold_more_is_left(conn, data, tmp_path, copy, why):
    """Leave a copy with other periods, another issue date or a part no parser could read."""
    add(conn, data, tmp_path, a=[JANUARY], b=copy)
    report = Fixer(conn, data).run()
    assert report.fixed == [] and names(conn) == ["a.pdf", "b.pdf"]
    assert why in report.left[0]


def test_two_bills_of_the_portal_are_not_copies(conn, data, tmp_path):
    """Leave two bills that Hera lists separately, e.g. one cancelled and issued again."""
    add(conn, data, tmp_path, a=[JANUARY], b=["Copia conforme\n", JANUARY])
    link_to_portal(conn, "a.pdf", "1")
    link_to_portal(conn, "b.pdf", "2")
    report = Fixer(conn, data).run()
    assert report.fixed == [] and "two different bills" in report.left[0]


def test_nothing_is_removed_when_the_kept_pdf_is_missing(conn, data, tmp_path):
    """Keep the only PDF left of a bill."""
    add(conn, data, tmp_path, a=[JANUARY], b=["Copia conforme\n", JANUARY])
    (data.root / conn.execute("SELECT archive_path FROM documents WHERE id = 1").fetchone()[0]).unlink()
    report = Fixer(conn, data).run()
    assert report.fixed == [] and "missing from the archive" in report.left[0]


def test_documents_of_an_older_parser_are_read_again(conn, data, tmp_path, monkeypatch):
    """Read the documents again when a parser is newer than their last run."""
    add(conn, data, tmp_path, a=[legacy_bill()])
    monkeypatch.setattr(GasParser, "version", GasParser.version + 1)
    assert Fixer(conn, data).run().fixed == ["parser_outdated: 1 document(s) read again by the current parsers"]
    assert Checker(conn).run() == []


def test_check_fix_on_the_command_line(conn, data, tmp_path, capsys):
    """Fix only with --fix, and list the findings that are left."""
    add(conn, data, tmp_path, a=[JANUARY], b=["Copia conforme\n", JANUARY])
    assert main(["--data-dir", str(data.root), "check"]) == 0
    assert "[duplicate_bill]" in capsys.readouterr().out and len(names(conn)) == 2
    assert main(["--data-dir", str(data.root), "check", "--fix"]) == 0
    out = capsys.readouterr().out
    assert "FIXED   duplicate_bill: removed b.pdf" in out and "Fixes: 1 done, 0 left" in out
    assert "Checks: 0 error(s), 0 warning(s), 0 info" in out
