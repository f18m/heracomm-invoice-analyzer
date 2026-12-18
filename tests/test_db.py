import sqlite3

import pytest

from conftest import POD, legacy_bill, make_pdf

from hera_analyzer.db import _migrations, connect, migrate, schema_version
from hera_analyzer.importer import reparse


def test_new_database_is_at_latest_version(conn):
    assert schema_version(conn) == _migrations()[-1][0]
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_reopening_does_not_reapply_migrations(data, conn):
    conn.close()
    again = connect(data.db_path)
    assert schema_version(again) == _migrations()[-1][0]
    again.close()


def test_newer_database_is_refused(conn):
    conn.execute("PRAGMA user_version = 999")
    with pytest.raises(RuntimeError, match="newer than this program"):
        migrate(conn)


def test_failed_migration_leaves_no_partial_schema(monkeypatch, tmp_path):
    monkeypatch.setattr("hera_analyzer.db._migrations",
                        lambda: [(1, "CREATE TABLE a (x); CREATE TABLE broken (;")])
    conn = sqlite3.connect(tmp_path / "x.db")
    with pytest.raises(sqlite3.Error):
        migrate(conn)
    assert schema_version(conn) == 0
    assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name = 'a'").fetchone()[0] == 0


def test_upgrade_from_schema_1_keeps_periods_until_reparse(monkeypatch, data, tmp_path):
    # a database written by version 0.2 (schema 1), with one imported bill
    all_migrations = _migrations()
    monkeypatch.setattr("hera_analyzer.db._migrations", lambda: all_migrations[:1])
    old = connect(data.db_path)
    old.execute("INSERT INTO documents (sha256, archive_path, original_name, size_bytes, imported_at)"
                " VALUES ('ab', 'pdfs/ab/ab.pdf', 'a.pdf', 1, '2026-01-01T00:00:00+00:00')")
    old.execute("INSERT INTO extraction_runs (document_id, parser, parser_version, ran_at, status)"
                " VALUES (1, 'electricity', 1, '2026-01-01T00:00:00+00:00', 'ok')")
    old.execute("INSERT INTO billing_periods (run_id, document_id, seq, utility, layout, period_start, period_end,"
                " quantity, unit, total_eur) VALUES (1, 1, 1, 'electricity', 'legacy', '2025-01-01', '2025-02-28',"
                " 350, 'kWh', 143.85)")
    old.commit()
    old.close()
    pdf = data.root / "pdfs" / "ab" / "ab.pdf"
    make_pdf(pdf, [legacy_bill()])

    monkeypatch.undo()
    conn = connect(data.db_path)
    assert schema_version(conn) == all_migrations[-1][0]
    (period,) = conn.execute("SELECT * FROM v_periods").fetchall()
    assert (period["supply_code"], period["supply_name"], period["kind"]) == (None, "unidentified electricity", "usage")

    reparse(conn, data)
    (period,) = conn.execute("SELECT * FROM v_periods WHERE utility = 'electricity'").fetchall()
    assert period["supply_code"] == POD
    conn.close()
