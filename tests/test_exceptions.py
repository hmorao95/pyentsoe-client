"""Tests for :mod:`pyentsoe.exceptions`."""

from __future__ import annotations

from wrapkit import http

import pyentsoe
from pyentsoe import exceptions


def test_hierarchy() -> None:
    """The exception classes keep their bases and their re-exports."""
    assert issubclass(exceptions.EntsoeError, Exception)
    for name in ("EntsoeAuthError", "EntsoeHTTPError", "NoMatchingDataError"):
        assert issubclass(getattr(exceptions, name), exceptions.EntsoeError)
    assert issubclass(exceptions.EntsoeRateLimitError, exceptions.EntsoeHTTPError)
    assert exceptions.RateLimitError is http.RateLimitError
    for name in exceptions.__all__:
        assert getattr(pyentsoe, name) is getattr(exceptions, name)
