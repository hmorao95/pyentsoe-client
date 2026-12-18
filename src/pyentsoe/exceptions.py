"""
This module defines the exceptions raised by pyentsoe.

Every error the API or the client raises derives from :class:`EntsoeError`.
A client asked to go faster than ``RATE_LIMIT`` raises wrapkit's
``RateLimitError``, re-exported here and from :mod:`pyentsoe`.
"""

from __future__ import annotations  # For postponed evaluation of annotations

from wrapkit.http import RateLimitError  # For re-exporting the too-fast throttle error

__all__ = [
    "EntsoeAuthError",
    "EntsoeError",
    "EntsoeHTTPError",
    "EntsoeRateLimitError",
    "NoMatchingDataError",
    "RateLimitError",
]


class EntsoeError(Exception):
    """This class is the base class for every pyentsoe error."""


class EntsoeAuthError(EntsoeError):
    """This class signals that the token is missing or the API rejected it."""


class EntsoeHTTPError(EntsoeError):
    """This class signals that the API answered with an HTTP error that retries did not fix."""


class NoMatchingDataError(EntsoeError):
    """This class signals that the API has no data for the query (acknowledgement reason code 999)."""


class EntsoeRateLimitError(EntsoeHTTPError):
    """
    This class signals that the API answered HTTP 429: the token went over 400 requests a minute.

    ENTSO-E then bans the token for about 10 minutes, so the request is not
    retried.
    """
