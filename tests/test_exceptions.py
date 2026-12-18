"""This module tests :mod:`pyentsoe.exceptions`."""

from __future__ import annotations  # For postponed evaluation of annotations

from wrapkit import http  # For wrapkit's RateLimitError

import pyentsoe  # For the package's re-exports
from pyentsoe import exceptions  # For the exception classes under test


def test_hierarchy() -> None:
    """This function checks that the exception classes keep their bases and their re-exports."""
    assert issubclass(exceptions.EntsoeError, Exception)
    for name in ("EntsoeAuthError", "EntsoeHTTPError", "NoMatchingDataError"):
        assert issubclass(getattr(exceptions, name), exceptions.EntsoeError)
    assert issubclass(exceptions.EntsoeRateLimitError, exceptions.EntsoeHTTPError)
    assert exceptions.RateLimitError is http.RateLimitError
    for name in exceptions.__all__:
        assert getattr(pyentsoe, name) is getattr(exceptions, name)
