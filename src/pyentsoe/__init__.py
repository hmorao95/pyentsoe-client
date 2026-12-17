"""
Public package interface for :mod:`pyentsoe`.

This package is a small client for the ENTSO-E Transparency Platform REST API.
The implementation lives in :mod:`pyentsoe.client`, :mod:`pyentsoe.parse`,
:mod:`pyentsoe.areas` and :mod:`pyentsoe.exceptions`; the names most callers
need are re-exported here, so ``from pyentsoe import EntsoeClient`` is enough.

Exports:
    EntsoeClient: The client; fetches day-ahead prices as pandas series.
    AREAS: Bidding-zone names mapped to their :class:`Area`.
    Area: One bidding zone (EIC code, time zone, label).
    lookup: Resolve a zone name or EIC code to an :class:`Area`.
    parse_prices: Parse a day-ahead price XML document into a series.
    RATE_LIMIT: The API's request limit, enforced by every client.
    EntsoeError, EntsoeAuthError, EntsoeHTTPError, EntsoeRateLimitError,
    NoMatchingDataError: Errors.
    RateLimitError: Raised when a client is asked to go faster than the limit.
    main: Entry point for the python-fire command-line interface.
"""

from __future__ import annotations

from pyentsoe.areas import AREAS, Area, lookup
from pyentsoe.cli import main
from pyentsoe.client import RATE_LIMIT, EntsoeClient
from pyentsoe.exceptions import (
    EntsoeAuthError,
    EntsoeError,
    EntsoeHTTPError,
    EntsoeRateLimitError,
    NoMatchingDataError,
    RateLimitError,
)
from pyentsoe.parse import parse_prices

__all__ = [
    "AREAS",
    "RATE_LIMIT",
    "Area",
    "EntsoeAuthError",
    "EntsoeClient",
    "EntsoeError",
    "EntsoeHTTPError",
    "EntsoeRateLimitError",
    "NoMatchingDataError",
    "RateLimitError",
    "lookup",
    "main",
    "parse_prices",
]

#: The package version (kept equal to pyproject.toml and CITATION.cff).
__version__ = "0.3.0"
