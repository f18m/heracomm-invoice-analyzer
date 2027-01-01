"""Where the data lives.

The data folder holds the database (hera.db) and the PDF archive (pdfs/). It is chosen,
in order, by the --data-dir option, the HERA_DATA_DIR environment variable, or ./data.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DATA_DIR = Path("data")


@dataclass(frozen=True, slots=True)
class DataDir:
    """The data folder: database, PDF archive and portal configuration.

    Attributes:
        root: The folder, as an absolute path.
    """

    root: Path

    @classmethod
    def resolve(cls, option: str | os.PathLike[str] | None = None) -> DataDir:
        """Choose the data folder.

        Args:
            option: The --data-dir option, if given.

        Returns:
            The folder given by the option, else by HERA_DATA_DIR, else ./data.
        """
        chosen = option or os.environ.get("HERA_DATA_DIR") or DEFAULT_DATA_DIR
        return cls(Path(chosen).expanduser().resolve())

    @property
    def db_path(self) -> Path:
        """Return the SQLite database file."""
        return self.root / "hera.db"

    @property
    def archive_dir(self) -> Path:
        """Return the folder of the archived PDFs."""
        return self.root / "pdfs"

    @property
    def removed_dir(self) -> Path:
        """Return the folder of the PDFs that `hera check --fix` took out of the archive."""
        return self.root / "removed"

    def archive_path_for(self, sha256: str) -> Path:
        """Return where a PDF with this content hash is archived.

        A two-level fan-out keeps directories small: pdfs/ab/abcdef....pdf.

        Args:
            sha256: The PDF's SHA-256, in hex.

        Returns:
            The archive path.
        """
        return self.archive_dir / sha256[:2] / f"{sha256}.pdf"
