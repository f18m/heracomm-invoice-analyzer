"""Archive and analyse Hera utility bills (electricity, gas, water)."""

from importlib.metadata import PackageNotFoundError, version

PROJECT_URL = "https://github.com/f18m/heracomm-invoice-analyzer"

try:
    # set at build time from the git tags (setuptools-scm, see pyproject.toml)
    __version__ = version("heracomm-invoice-analyzer")
except PackageNotFoundError:  # running from a source tree that was never installed
    __version__ = "0+unknown"
