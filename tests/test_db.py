import sqlite3

import pytest

from hera_analyzer.db import _migrations, connect, migrate, schema_version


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
