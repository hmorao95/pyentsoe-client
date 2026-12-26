"""
This module is the public package interface for :mod:`pyentsoe`.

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

from __future__ import annotations  # For postponed evaluation of annotations

from pyentsoe.areas import AREAS, Area, lookup  # For re-exporting the zones and lookup
from pyentsoe.cli import main  # For re-exporting the CLI entry point
from pyentsoe.client import RATE_LIMIT, EntsoeClient  # For the client and rate limit
from pyentsoe.exceptions import (
    EntsoeAuthError,  # For re-exporting the token error
    EntsoeError,  # For re-exporting the base error
    EntsoeHTTPError,  # For re-exporting the HTTP error
    EntsoeRateLimitError,  # For re-exporting the HTTP 429 error
    NoMatchingDataError,  # For re-exporting the no-data error
    RateLimitError,  # For re-exporting the too-fast throttle error
)
from pyentsoe.parse import parse_prices  # For re-exporting the price parser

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
__version__ = "0.5.0"
