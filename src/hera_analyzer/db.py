"""SQLite store: connection setup and schema migrations.

Migrations are the numbered files in migrations/ (NNNN_name.sql), applied in order;
the database's PRAGMA user_version records the last one applied.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

_MIGRATION_NAME = re.compile(r"^(\d{4})_[\w-]+\.sql$")


@dataclass(frozen=True, slots=True)
class Migration:
    """One numbered schema migration.

    Attributes:
        number: Its number, 1 to N.
        sql: The SQL script.
    """

    number: int
    sql: str

    @classmethod
    def bundled(cls) -> list[Migration]:
        """Load the migrations shipped with the package, in order.

        Returns:
            The migrations, numbered 1..N.

        Raises:
            RuntimeError: If the numbers have gaps.
        """
        found = []
        for entry in resources.files("hera_analyzer.migrations").iterdir():
            match = _MIGRATION_NAME.match(entry.name)
            if match:
                found.append(cls(int(match.group(1)), entry.read_text(encoding="utf-8")))
        found.sort(key=lambda m: m.number)
        numbers = [m.number for m in found]
        if numbers != list(range(1, len(numbers) + 1)):
            raise RuntimeError(f"migrations must be numbered 1..N without gaps, found {numbers}")
        return found


class Database:
    """A connection to the program's SQLite database, with an up-to-date schema.

    Attributes:
        conn: The connection; rows come back as sqlite3.Row.
    """

    def __init__(self, conn: sqlite3.Connection, migrations: list[Migration] | None = None) -> None:
        """Wrap a connection.

        Args:
            conn: An open connection.
            migrations: The migrations to apply (default: those bundled with the package).
        """
        self.conn = conn
        self.migrations = Migration.bundled() if migrations is None else migrations

    @classmethod
    def open(cls, db_path: Path) -> Database:
        """Open (creating if needed) the database and bring its schema up to date.

        Args:
            db_path: The database file.

        Returns:
            The migrated database.
        """
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        # WAL lets readers such as Grafana query the file while `hera` writes to it
        conn.execute("PRAGMA journal_mode = WAL")
        database = cls(conn)
        database.migrate()
        return database

    @property
    def schema_version(self) -> int:
        """Return the number of the last migration applied."""
        version: int = self.conn.execute("PRAGMA user_version").fetchone()[0]
        return version

    def migrate(self) -> int:
        """Apply pending migrations, each in its own transaction.

        Returns:
            The new schema version.

        Raises:
            RuntimeError: If the database is newer than this program.
            sqlite3.Error: If a migration fails (it is rolled back).
        """
        current = self.schema_version
        latest = self.migrations[-1].number if self.migrations else 0
        if current > latest:
            raise RuntimeError(
                f"database schema version {current} is newer than this program supports ({latest}); "
                "upgrade hera-analyzer"
            )
        for migration in self.migrations:
            if migration.number <= current:
                continue
            # executescript commits first, so wrap the migration and the version bump explicitly
            try:
                self.conn.executescript(f"BEGIN;\n{migration.sql}\nPRAGMA user_version = {migration.number};\nCOMMIT;")
            except sqlite3.Error:
                if self.conn.in_transaction:
                    self.conn.rollback()
                raise
        return self.schema_version
