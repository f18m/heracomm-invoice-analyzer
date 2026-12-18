"""The program's version, which comes from the git tags at build time."""

from importlib.metadata import version

import pytest
from packaging.version import Version

import hera_analyzer
from hera_analyzer.cli import main


def test_version_is_the_installed_one(capsys):
    """Report the version the package was built with, not a number written in the code."""
    installed = version("heracomm-invoice-analyzer")
    assert hera_analyzer.__version__ == installed
    assert Version(installed) >= Version("0.8.0")
    with pytest.raises(SystemExit):
        main(["--version"])
    assert capsys.readouterr().out.strip() == f"hera {installed}"
