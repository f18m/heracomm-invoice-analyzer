"""SQLite store: connection setup and schema migrations.

Migrations are the numbered files in migrations/ (NNNN_name.sql), applied in order;
the database's PRAGMA user_version records the last one applied.
"""
from __future__ import annotations

import re
import sqlite3
from importlib import resources
from pathlib import Path

_MIGRATION_NAME = re.compile(r"^(\d{4})_[\w-]+\.sql$")


def _migrations() -> list[tuple[int, str]]:
    found = []
    for entry in resources.files("hera_analyzer.migrations").iterdir():
        match = _MIGRATION_NAME.match(entry.name)
        if match:
            found.append((int(match.group(1)), entry.read_text(encoding="utf-8")))
    found.sort()
    numbers = [n for n, _ in found]
    if numbers != list(range(1, len(numbers) + 1)):
        raise RuntimeError(f"migrations must be numbered 1..N without gaps, found {numbers}")
    return found


def schema_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def migrate(conn: sqlite3.Connection) -> int:
    """Apply pending migrations, each in its own transaction. Returns the new version."""
    current = schema_version(conn)
    migrations = _migrations()
    latest = migrations[-1][0] if migrations else 0
    if current > latest:
        raise RuntimeError(
            f"database schema version {current} is newer than this program supports ({latest}); upgrade hera-analyzer"
        )
    for number, sql in migrations:
        if number <= current:
            continue
        # executescript commits first, so wrap the migration and the version bump explicitly
        try:
            conn.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version = {number};\nCOMMIT;")
        except sqlite3.Error:
            if conn.in_transaction:
                conn.rollback()
            raise
    return schema_version(conn)


def connect(db_path: Path) -> sqlite3.Connection:
    """Open (creating if needed) the database and bring its schema up to date."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL lets readers such as Grafana query the file while `hera` writes to it
    conn.execute("PRAGMA journal_mode = WAL")
    migrate(conn)
    return conn
