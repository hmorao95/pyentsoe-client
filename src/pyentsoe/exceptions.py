"""Exceptions raised by pyentsoe."""

from __future__ import annotations


class EntsoeError(Exception):
    """Base class for every pyentsoe error."""


class EntsoeAuthError(EntsoeError):
    """The token is missing or the API rejected it."""


class EntsoeHTTPError(EntsoeError):
    """The API answered with an HTTP error that retries did not fix."""


class NoMatchingDataError(EntsoeError):
    """The API has no data for the query (acknowledgement reason code 999)."""


class EntsoeRateLimitError(EntsoeHTTPError):
    """
    The API answered HTTP 429: the token went over 400 requests a minute.

    ENTSO-E then bans the token for about 10 minutes, so the request is not
    retried.
    """
