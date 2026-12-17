"""Tests for the package interface: exports and versions."""

from __future__ import annotations

import pyentsoe
from fakes import ROOT
from pyentsoe import cli


# -- metadata --------------------------------------------------------------
def test_version_matches_citation_and_package() -> None:
    """pyproject.toml, CITATION.cff, the README and ``__version__`` agree."""
    pyproject = (ROOT / "pyproject.toml").read_text("utf-8")
    version = pyproject.split('\nversion = "', 1)[1].split('"', 1)[0]
    citation = (ROOT / "CITATION.cff").read_text("utf-8")
    readme = (ROOT / "README.md").read_text("utf-8")
    assert f'version: "{version}"' in citation
    assert f"(version {version})" in readme
    assert pyentsoe.__version__ == version


def test_public_names() -> None:
    """The package exports the same names as before the move to the standard layout."""
    assert sorted(pyentsoe.__all__) == [
        "AREAS",
        "Area",
        "EntsoeAuthError",
        "EntsoeClient",
        "EntsoeError",
        "EntsoeHTTPError",
        "EntsoeRateLimitError",
        "NoMatchingDataError",
        "RATE_LIMIT",
        "RateLimitError",
        "lookup",
        "main",
        "parse_prices",
    ]
    assert pyentsoe.main is cli.main
