"""The `hera` command: one class per command, grouped by area in this package."""

from __future__ import annotations

import argparse
import sys

from hera_analyzer import __version__
from hera_analyzer.cli.archive import (
    CheckCommand,
    DumpTextCommand,
    ImportCommand,
    ListCommand,
    ReparseCommand,
    SuppliesCommand,
)
from hera_analyzer.cli.base import Command, Console
from hera_analyzer.cli.outputs import ExportCommand, ReportCommand
from hera_analyzer.cli.portal_commands import LoginCheckCommand, PortalGroup, ReadingsCheckCommand, SyncCommand
from hera_analyzer.cli.server_commands import NotifyTestCommand, ServeCommand
from hera_analyzer.config import DataDir


class App:
    """The `hera` program: parses the command line and runs the command."""

    def __init__(self, commands: list[Command] | None = None) -> None:
        """Offer these commands (default: all of them, in `hera --help` order)."""
        self.commands = self.default_commands() if commands is None else commands

    @staticmethod
    def default_commands() -> list[Command]:
        """Return every command, in the order `hera --help` lists them."""
        console = Console()
        return [
            ImportCommand(console),
            ReparseCommand(console),
            CheckCommand(console),
            ListCommand(),
            SuppliesCommand(),
            ReportCommand(),
            ExportCommand(),
            PortalGroup([LoginCheckCommand(), ReadingsCheckCommand(), SyncCommand(console)]),
            ServeCommand(),
            NotifyTestCommand(),
            DumpTextCommand(),
        ]

    def parser(self) -> argparse.ArgumentParser:
        """Return the command-line parser."""
        parser = argparse.ArgumentParser(prog="hera", description="Archive and analyse Hera utility bills.")
        parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
        parser.add_argument(
            "--data-dir", help="data folder (database and PDF archive); default $HERA_DATA_DIR or ./data"
        )
        subparsers = parser.add_subparsers(dest="command", required=True)
        for command in self.commands:
            command.register(subparsers)
        return parser

    def run(self, argv: list[str] | None = None) -> int:
        """Parse the command line and run the command.

        Args:
            argv: The arguments (default: sys.argv[1:]).

        Returns:
            The exit code.
        """
        args = self.parser().parse_args(argv)
        data = DataDir.resolve(args.data_dir)
        handler: Command = args.handler
        try:
            return handler.run(args, data)
        except FileNotFoundError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2


def main(argv: list[str] | None = None) -> int:
    """Run `hera` and return its exit code."""
    return App().run(argv)


if __name__ == "__main__":
    sys.exit(main())
