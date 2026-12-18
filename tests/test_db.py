"""Database setup and schema migrations."""

import sqlite3

import pytest

from conftest import POD, legacy_bill, make_pdf
from hera_analyzer.db import Database, Migration
from hera_analyzer.importer import Importer


def test_new_database_is_at_latest_version(conn):
    """New database is at latest version."""
    assert Database(conn).schema_version == Migration.bundled()[-1].number
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_reopening_does_not_reapply_migrations(data, conn):
    """Reopening does not reapply migrations."""
    conn.close()
    again = Database.open(data.db_path)
    assert again.schema_version == Migration.bundled()[-1].number
    again.conn.close()


def test_newer_database_is_refused(conn):
    """Newer database is refused."""
    conn.execute("PRAGMA user_version = 999")
    with pytest.raises(RuntimeError, match="newer than this program"):
        Database(conn).migrate()


def test_failed_migration_leaves_no_partial_schema(tmp_path):
    """Failed migration leaves no partial schema."""
    database = Database(
        sqlite3.connect(tmp_path / "x.db"), [Migration(1, "CREATE TABLE a (x); CREATE TABLE broken (;")]
    )
    conn = database.conn
    with pytest.raises(sqlite3.Error):
        database.migrate()
    assert database.schema_version == 0
    assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name = 'a'").fetchone()[0] == 0


def test_upgrade_from_schema_1_keeps_periods_until_reparse(data, tmp_path):
    # a database written by version 0.2 (schema 1), with one imported bill
    """Upgrade from schema 1 keeps periods until reparse."""
    all_migrations = Migration.bundled()
    data.root.mkdir(parents=True)
    old = sqlite3.connect(data.db_path)
    Database(old, all_migrations[:1]).migrate()
    old.execute(
        "INSERT INTO documents (sha256, archive_path, original_name, size_bytes, imported_at)"
        " VALUES ('ab', 'pdfs/ab/ab.pdf', 'a.pdf', 1, '2026-01-01T00:00:00+00:00')"
    )
    old.execute(
        "INSERT INTO extraction_runs (document_id, parser, parser_version, ran_at, status)"
        " VALUES (1, 'electricity', 1, '2026-01-01T00:00:00+00:00', 'ok')"
    )
    old.execute(
        "INSERT INTO billing_periods (run_id, document_id, seq, utility, layout, period_start, period_end,"
        " quantity, unit, total_eur) VALUES (1, 1, 1, 'electricity', 'legacy', '2025-01-01', '2025-02-28',"
        " 350, 'kWh', 143.85)"
    )
    old.commit()
    old.close()
    pdf = data.root / "pdfs" / "ab" / "ab.pdf"
    make_pdf(pdf, [legacy_bill()])

    database = Database.open(data.db_path)
    conn = database.conn
    assert database.schema_version == all_migrations[-1].number
    (period,) = conn.execute("SELECT * FROM v_periods").fetchall()
    assert (period["supply_code"], period["supply_name"], period["kind"]) == (None, "unidentified electricity", "usage")

    Importer(conn, data).reparse()
    (period,) = conn.execute("SELECT * FROM v_periods WHERE utility = 'electricity'").fetchall()
    assert period["supply_code"] == POD
    conn.close()
