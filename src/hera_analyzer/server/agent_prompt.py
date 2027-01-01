"""The prompt of the Export page: tells an AI agent how to read this server's data."""

from __future__ import annotations

import sqlite3

from jinja2 import Environment

from hera_analyzer.export import EXPORT_HELP, EXPORTS, CsvExporter


class AgentPrompt:
    """Writes the prompt from the exports as they are, so it cannot drift from them."""

    def __init__(self, conn: sqlite3.Connection, env: Environment) -> None:
        """Describe this database's exports.

        Args:
            conn: The database connection, to read each export's columns.
            env: The Jinja2 environment with the server's templates.
        """
        self.exporter = CsvExporter(conn)
        self.env = env

    def text(self, base_url: str, needs_password: bool) -> str:
        """Return the prompt.

        Args:
            base_url: The server's address as the browser reaches it, without a final slash.
            needs_password: Whether the server asks for the UI password. The password itself is
                never in the prompt: the agent is told to ask for it.

        Returns:
            Plain text (Markdown).
        """
        exports = [(name, EXPORT_HELP[name], self.exporter.columns(name)) for name in EXPORTS]
        return self.env.get_template("agent_prompt.md.j2").render(
            base_url=base_url, needs_password=needs_password, exports=exports
        )
