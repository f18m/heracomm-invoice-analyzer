"""Where the data lives.

The data folder holds the database (hera.db) and the PDF archive (pdfs/). It is chosen,
in order, by the --data-dir option, the HERA_DATA_DIR environment variable, or ./data.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DATA_DIR = Path("data")


@dataclass(frozen=True)
class DataDir:
    root: Path

    @classmethod
    def resolve(cls, option: str | os.PathLike | None = None) -> "DataDir":
        chosen = option or os.environ.get("HERA_DATA_DIR") or DEFAULT_DATA_DIR
        return cls(Path(chosen).expanduser().resolve())

    @property
    def db_path(self) -> Path:
        return self.root / "hera.db"

    @property
    def archive_dir(self) -> Path:
        return self.root / "pdfs"

    def archive_path_for(self, sha256: str) -> Path:
        # two-level fan-out keeps directories small: pdfs/ab/abcdef....pdf
        return self.archive_dir / sha256[:2] / f"{sha256}.pdf"
