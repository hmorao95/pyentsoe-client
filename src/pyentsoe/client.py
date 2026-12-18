"""
A small client for the ENTSO-E Transparency Platform REST API.

The API (``https://web-api.tp.entsoe.eu/api``) needs a free personal token.
Register on the Transparency Platform, then ask for "Restful API access" by email
to ``transparency@entsoe.eu``. The token is read from the ``ENTSOE_API_TOKEN``
environment variable or passed to :class:`EntsoeClient`. It is sent as a query
parameter, so this module redacts it from every error message and log record
and never writes it to disk.
Requests go through a :class:`requests.Session`, by way of wrapkit's
:class:`~wrapkit.client.BaseClient`.
"""

from __future__ import annotations

import contextlib
import dataclasses
import itertools
import math
import os
import time
import urllib.parse
from typing import TYPE_CHECKING, Any, Literal, overload, override

import pandas as pd
import requests
from wrapkit.client import BaseClient
from wrapkit.frames import period_end, period_start
from wrapkit.http import RateLimit, RateLimitError, RetryPolicy
from wrapkit.log import package_logger

from pyentsoe._frames import as_polars as as_polars_frame
from pyentsoe._frames import finish_tidy, new_rows, update_csv_file, write_parquet
from pyentsoe.areas import AREAS, DE_LU_SPLIT, lookup
from pyentsoe.exceptions import (
    EntsoeAuthError,
    EntsoeError,
    EntsoeHTTPError,
    EntsoeRateLimitError,
    NoMatchingDataError,
)
from pyentsoe.parse import parse_prices, raise_for_acknowledgement

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    import polars as pl
    from wrapkit.http import GiveUpEvent, RetryEvent

DEFAULT_BASE_URL = "https://web-api.tp.entsoe.eu/api"
TOKEN_ENV = "ENTSOE_API_TOKEN"  # ruff: ignore[hardcoded-password-string] - the variable name, not a token
_RETRY_CODES = frozenset({500, 502, 503, 504})
_HTTP_BAD_REQUEST = 400
_HTTP_UNAUTHORIZED = 401
_HTTP_TOO_MANY = 429

#: The API's request limit: 400 requests a minute per token. A token that goes
#: over it is banned for about 10 minutes. Every request waits on a throttle
#: built from this limit, so the client never sends faster.
RATE_LIMIT = RateLimit(
    per_minute=400,
    source=(
        "https://transparencyplatform.zendesk.com/hc/en-us/articles/12783148966036"
        " (read 2026-12-05)"
    ),
)


@dataclasses.dataclass(frozen=True)
class _PowerBackoff(RetryPolicy):
    """
    The client's retry rules: a backoff of ``base ** k`` seconds, no jitter.

    Retry number ``k + 1`` waits ``base ** k`` seconds (1, 2, 4, ... with the
    default ``retry_backoff=2.0``), with no cap and no jitter. A numeric
    ``Retry-After`` on a 503 is the shortest wait: the wait is the larger of
    the two. One longer than ``max_retry_after`` (120 s) ends the retries.
    ``RetryPolicy.growth`` cannot express this for a ``base`` below 1, which
    the constructor accepts, so :meth:`wait` computes the power itself.

    Attributes:
        base (float): The ``retry_backoff`` the client was given.
    """

    base: float = 2.0

    @override
    def wait(
        self, attempt: int, status: int | None = None, retry_after: str | None = None
    ) -> float:
        """
        Return how long to wait after failed attempt ``attempt``.

        Args:
            attempt (int): The attempt that just failed, starting at 1.
            status (int | None): Its HTTP status, or ``None`` for a network
                error.
            retry_after (str | None): Its ``Retry-After`` header, if any.

        Returns:
            float: ``base ** (attempt - 1)``, or the server's ``Retry-After``
            if that is longer.
        """
        floor = self.retry_after(status, retry_after) or 0.0
        return max(self.base ** (attempt - 1), floor)


# Network failures worth another attempt: refused or dropped connections (which
# include connect timeouts and failed certificate checks), read timeouts and a
# body cut off mid-transfer.
_RETRYABLE_ERRORS = (
    requests.ConnectionError,
    requests.Timeout,
    requests.exceptions.ChunkedEncodingError,
)

# HTTP 5xx and the network errors above are retried; HTTP 429 never is, and a
# numeric ``Retry-After`` is read on a 503 only.
_RETRY_POLICY = _PowerBackoff(
    max_retries=3,
    statuses=_RETRY_CODES,
    retry_after_statuses=frozenset({503}),
    jitter=False,
    max_wait=math.inf,
    transport_errors=_RETRYABLE_ERRORS,
    retry_certificate_errors=True,
)

# Carried by every session the client creates, and sent in place of requests'
# default on a caller's session; a User-Agent of the caller's own is kept.
_USER_AGENT = "entsoe-api (+https://github.com/hmorao95/entsoe-api)"

#: Unit of day-ahead prices (document type A44), used in the tidy shape.
PRICE_UNIT = "EUR/MWh"

#: Pseudo-area selecting :meth:`EntsoeClient.day_ahead_prices_spliced` in the
#: file writers and incremental updates.
SPLICED_AREA = "DE_SPLICED"

# The package logger. As a library it only emits records; its NullHandler keeps
# them silent until an application (or the CLI, see ``cli._configure_logging``)
# attaches a handler, e.g. ``logging.getLogger("pyentsoe").setLevel("DEBUG")``.
_log = package_logger("pyentsoe")


def _utc(value: str | pd.Timestamp) -> pd.Timestamp:
    """
    Return a timestamp in UTC; naive input is read as UTC.

    Text at year, quarter or month precision (``"2024"``, ``"2024-Q2"``,
    ``"2024-06"`` or ``"202406"``) is the first instant of that period, the
    same labels :func:`_end_utc` accepts.

    Args:
        value (str | pd.Timestamp): A period label, date, date-time or
            timestamp.

    Returns:
        pd.Timestamp: The same instant, timezone-aware in UTC.
    """
    stamp = period_start(value) if isinstance(value, str) else pd.Timestamp(value)
    return stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")


def _end_utc(value: str | pd.Timestamp) -> pd.Timestamp:
    """
    Return the exclusive UTC upper bound for an ``end`` argument.

    Start and end are inclusive periods: an end given at year, quarter or
    month precision (``"2023"``, ``"2023-Q2"`` or ``"2023Q2"``, ``"2023-06"``)
    covers that whole period, so the bound is the start of the next one
    (``2024-01-01``, ``2023-07-01``, ``2023-07-01``). A date, date-time or
    timestamp is an exact instant and stays the exclusive bound.

    Args:
        value (str | pd.Timestamp): The ``end`` the caller passed.

    Returns:
        pd.Timestamp: The exclusive upper bound, timezone-aware in UTC.
    """
    return _utc(period_end(value) if isinstance(value, str) else value)


def _api_time(stamp: pd.Timestamp) -> str:
    """
    Format a timestamp the way the API's ``periodStart``/``periodEnd`` expect.

    Args:
        stamp (pd.Timestamp): A UTC timestamp.

    Returns:
        str: The timestamp as ``yyyyMMddHHmm``.
    """
    return stamp.strftime("%Y%m%d%H%M")


def year_chunks(
    start: pd.Timestamp, end: pd.Timestamp
) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    """
    Split [start, end) at UTC new years; the API serves at most one year per call.

    Args:
        start (pd.Timestamp): Start of the range (UTC, inclusive).
        end (pd.Timestamp): End of the range (UTC, exclusive).

    Returns:
        list[tuple[pd.Timestamp, pd.Timestamp]]: Consecutive ``(start, end)`` pairs
        that cover the range.
    """
    edges = [start]
    year = start.year + 1
    while (boundary := pd.Timestamp(f"{year}-01-01", tz="UTC")) < end:
        edges.append(boundary)
        year += 1
    edges.append(end)
    return list(itertools.pairwise(edges))


class EntsoeClient(BaseClient):
    """
    Client for the ENTSO-E Transparency Platform.

    Every request goes through :meth:`raw`, which adds the token. The session,
    User-Agent, timeout, throttle, retries and token masking come from
    :class:`wrapkit.client.BaseClient`; HTTP goes through a
    :class:`requests.Session`, created by the client or passed in.
    """

    distribution = "entsoe-api"
    project_url = "https://github.com/hmorao95/entsoe-api"
    default_base_url = DEFAULT_BASE_URL
    default_timeout = 120.0
    rate_limit = RATE_LIMIT
    retry_policy = _RETRY_POLICY
    logger = _log
    error_class = EntsoeError
    key_env = TOKEN_ENV
    key_params = ("securityToken",)
    # The answers are XML, read as bytes; their encoding is left alone.
    response_encoding = None
    # A caller's session keeps its own User-Agent.
    force_user_agent = False

    def __init__(  # ruff: ignore[too-many-arguments] - networking settings are keyword-only knobs
        self,
        token: str | None = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 120,
        max_retries: int = 3,
        retry_backoff: float = 2.0,
        throttle: float | None = 0.2,
        session: requests.Session | None = None,
    ) -> None:
        """
        Create a client.

        Args:
            token (str | None): The API token. If omitted, ``ENTSOE_API_TOKEN`` is
                used. A missing token is an error only when a request is made.
            base_url (str): API root (``http`` or ``https``), overridable for
                testing.
            timeout (float): Seconds to wait for one response.
            max_retries (int): Retries for HTTP 5xx and network errors (HTTP
                429 is never retried).
            retry_backoff (float): Base of the exponential backoff, in seconds.
            throttle (float | None): Least time between two requests, in
                seconds, counted before every attempt (retries included). The
                API allows 400 requests a minute per token
                (:data:`RATE_LIMIT`, one request every 0.15 s); the default
                0.2 s stays below that. A larger value slows down; ``None`` or
                ``0`` means the limit's own spacing, not no throttle. Clients
                with the same API host share one budget in this process.
            session (requests.Session | None): A pre-configured session (for
                proxies, adapters or connection pooling), used exactly as
                passed, headers untouched. If omitted, the client creates one
                that sends the package's User-Agent.

        Raises:
            ValueError: If ``base_url`` is not an ``http`` or ``https`` URL.
            RateLimitError: If ``throttle`` is shorter than the 0.15 s the
                API's limit allows (a ``wrapkit.http.RateLimitError``, a
                ``ValueError``).
        """
        root = base_url.rstrip("/")
        if urllib.parse.urlsplit(root).scheme not in {"http", "https"}:
            msg = f"base_url must be an http(s) URL, got {base_url!r}"
            raise ValueError(msg)
        if throttle and throttle < RATE_LIMIT.interval:
            msg = (
                f"throttle={throttle} s is shorter than the API allows: 400 requests "
                f"a minute per token, one every {RATE_LIMIT.interval:g} s."
            )
            raise RateLimitError(msg)
        # Read by _retry_policy, for every request.
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        # Seconds the last attempt's send took, for the DEBUG answer line.
        self._elapsed = 0.0
        super().__init__(
            api_key=token,
            base_url=root,
            timeout=timeout,
            session=session,
            requests_per_second=1.0 / throttle if throttle else None,
        )
        self.throttle = self._throttle.interval
        if session is None:
            # The session the client creates carries the User-Agent itself,
            # as before (BaseClient would otherwise add it to each request).
            self.session.headers["User-Agent"] = self.user_agent

    # -- settings ------------------------------------------------------------
    @override
    def _resolve_key(self, api_key: str | None) -> str | None:
        """
        Return the token: the one given, else ``ENTSOE_API_TOKEN``.

        An empty ``token`` also falls back to the environment, and the token
        is used exactly as given (not stripped).

        Args:
            api_key (str | None): The ``token`` argument.

        Returns:
            str | None: The token, or ``None`` when there is none.
        """
        return api_key or os.environ.get(TOKEN_ENV) or None

    @override
    def _user_agent(self) -> str:
        """
        Return the package's User-Agent, ``entsoe-api (+<project URL>)``.

        Returns:
            str: The User-Agent sent unless a caller's session has its own.
        """
        return _USER_AGENT

    @override
    def _throttle_key(self) -> str:
        """
        Return the key the throttle shares its request history under.

        Returns:
            str: The base URL's network location (host and any port), so
            clients of one API host share one budget.
        """
        return urllib.parse.urlsplit(self.base_url).netloc

    @override
    def _retry_policy(self) -> RetryPolicy:
        """
        Return the retry rules for the current ``max_retries`` and ``retry_backoff``.

        Returns:
            RetryPolicy: HTTP 500, 502, 503 and 504 and network errors are
            retried up to ``max_retries`` times, retry number ``k + 1``
            waiting ``retry_backoff ** k`` seconds, or a 503's numeric
            ``Retry-After`` if that is longer (see :class:`_PowerBackoff`).
        """
        return dataclasses.replace(
            _RETRY_POLICY, max_retries=self.max_retries, base=self.retry_backoff
        )

    @override
    def _repr_fields(self) -> dict[str, object]:
        """
        Return what ``repr`` shows: the base URL, whether a token is set, the timeout.

        Returns:
            dict[str, object]: ``base_url``, then ``api_key`` (``set`` or
            ``unset``, never the token) and ``timeout``.
        """
        return {"base_url": self.base_url, **super()._repr_fields()}

    # -- low level -----------------------------------------------------------
    def raw(self, params: dict[str, str]) -> bytes:
        """
        GET the API with ``params`` (token added here) and return the XML bytes.

        Every attempt, retries included, first waits on the client's throttle.
        HTTP 5xx and network errors are retried (see :meth:`_retry_policy`).
        HTTP 429 is not retried: it means the token went over 400 requests a
        minute, and ENTSO-E then bans it for about 10 minutes, longer than any
        retry would wait. A numeric ``Retry-After`` on a 503 is waited out in
        full; one longer than 120 s ends the retries.

        Args:
            params (dict[str, str]): Query parameters other than the token.

        Returns:
            bytes: The response body.

        Raises:
            EntsoeAuthError: If no token is set, or on HTTP 401.
        """
        if not self._api_key:
            msg = (
                f"No ENTSO-E token. Pass token=... or set the {TOKEN_ENV} environment "
                "variable (ask transparency@entsoe.eu for Restful API access)."
            )
            raise EntsoeAuthError(msg)
        query = {"securityToken": self._api_key, **params}
        resp = self._send(
            "GET", self.base_url, params=query, retry_policy=self._retry_policy()
        )
        return resp.content

    @override
    def _announce(
        self,
        method: str,
        label: str,
        pairs: list[tuple[str, Any]],
        body: object = None,
    ) -> None:
        """
        Log a request at DEBUG: the method, the base URL and the parameters we chose.

        Args:
            method (str): The HTTP method.
            label (str): The base URL.
            pairs (list[tuple[str, Any]]): The query parameters; the token is
                left out of the line.
            body (object): The request body (none: every request is a GET).
        """
        del body
        shown = [(k, v) for k, v in pairs if k not in self.key_params]
        self.logger.debug("%s %s %s", method, label, urllib.parse.urlencode(shown))

    @override
    def _attempt_guard(self) -> contextlib.AbstractContextManager[object]:
        """
        Time each attempt's send, for the DEBUG answer line of :meth:`_on_answer`.

        Returns:
            contextlib.AbstractContextManager[object]: A context that stores
            the seconds it was held in ``_elapsed``.
        """
        return self._timed()

    @contextlib.contextmanager
    def _timed(self) -> Generator[None]:
        """
        Store the seconds the ``with`` block took in ``_elapsed``.

        Yields:
            None: Control to the block.
        """
        started = time.monotonic()
        try:
            yield
        finally:
            self._elapsed = time.monotonic() - started

    @override
    def _on_answer(self, resp: requests.Response, attempt: int) -> None:
        """
        Log every answer at DEBUG: its status, timing and, on success, its size.

        Args:
            resp (requests.Response): The answer.
            attempt (int): The attempt that got it (not logged).
        """
        del attempt
        status = resp.status_code
        if status >= _HTTP_BAD_REQUEST:
            self.logger.debug("HTTP %s in %.2fs", status, self._elapsed)
        else:
            self.logger.debug(
                "HTTP %s in %.2fs, %d bytes", status, self._elapsed, len(resp.content)
            )

    @override
    def _on_retry(self, event: RetryEvent) -> None:
        """
        Log a retry at WARNING: ``<reason>; retrying in <s>s (attempt <n> of <total>)``.

        Args:
            event (RetryEvent): The retry; the reason is ``HTTP <status>`` or
                ``Network error: <error>`` with the token masked.
        """
        reason = (
            f"HTTP {event.status}"
            if event.error is None
            else self._mask(f"Network error: {event.error}")
        )
        self.logger.warning(
            "%s; retrying in %.1fs (attempt %d of %d)",
            reason,
            event.wait,
            event.attempt,
            event.attempts,
        )

    @override
    def _on_give_up(self, event: GiveUpEvent) -> None:
        """
        Log nothing for a ``Retry-After`` too long to wait out.

        The answer then goes to :meth:`_check`, which raises
        :class:`EntsoeHTTPError`.

        Args:
            event (GiveUpEvent): The header and the seconds read from it.
        """
        del event

    @override
    def _no_attempts(self, label: str) -> Exception:
        """
        Return the error for a negative ``max_retries``: no request is sent.

        Args:
            label (str): The request's name (unused).

        Returns:
            Exception: An :class:`EntsoeError`.
        """
        del label
        msg = "ENTSO-E request failed after retries: None"
        return EntsoeError(msg)

    @override
    def _transport_error(self, exc: BaseException, label: str) -> BaseException:
        """
        Return the error for a network failure that retries did not fix.

        Args:
            exc (BaseException): The error ``requests`` raised; its message
                may quote the URL, token included.
            label (str): The request's name (unused).

        Returns:
            BaseException: An :class:`EntsoeError` with the token masked.
        """
        del label
        return EntsoeError(self._mask(f"ENTSO-E request failed: {exc}"))

    @override
    def _check(self, resp: requests.Response, label: str) -> None:
        """
        Raise the package's error for an HTTP error answer.

        Args:
            resp (requests.Response): The final answer.
            label (str): The request's name (unused).

        Raises:
            EntsoeAuthError: On HTTP 401.
            EntsoeRateLimitError: On HTTP 429 (the token is banned for about
                10 minutes).
            EntsoeHTTPError: On any other HTTP error, including a 400 whose
                body is not an acknowledgement document.
        """
        del label
        status = resp.status_code
        if status < _HTTP_BAD_REQUEST:
            return
        if status == _HTTP_UNAUTHORIZED:
            msg = "ENTSO-E rejected the token (HTTP 401)."
            raise EntsoeAuthError(msg)
        if status == _HTTP_BAD_REQUEST and resp.content:
            raise_for_acknowledgement(resp.content)
        if status == _HTTP_TOO_MANY:
            msg = (
                "ENTSO-E returned HTTP 429: the token went over the limit of "
                "400 requests a minute and is banned for about 10 minutes. "
                "Wait before trying again, and check that no other process "
                "uses the same token."
            )
            raise EntsoeRateLimitError(msg)
        msg = f"ENTSO-E returned HTTP {status}"
        raise EntsoeHTTPError(msg)

    # -- day-ahead prices --------------------------------------------------
    def _prices(
        self,
        area: str,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        *,
        tz: str | None = None,
    ) -> pd.Series:
        """
        Return day-ahead prices (EUR/MWh) for one bidding zone over [start, end).

        Long ranges are split into yearly calls. Resolution follows the market:
        hourly until the 2025 switch to 15-minute products, 15-minute after.
        Chunks with no data are skipped.

        Args:
            area (str): A zone name from :data:`pyentsoe.AREAS` or an EIC code.
            start (str | pd.Timestamp): Start of the range (naive means UTC).
            end (str | pd.Timestamp): End of the range: exclusive for a date or
                timestamp; a year, quarter or month covers that whole period.
            tz (str | None): Time zone of the returned index. UTC if omitted;
                ``"local"`` uses the zone's own time.

        Returns:
            pd.Series: Prices named ``price`` with a ``time`` index.

        Raises:
            ValueError: If ``end`` is not after ``start``.
            NoMatchingDataError: If every chunk is empty.
        """
        info = lookup(area)
        # The name in the canonical case, so the tidy ``area`` key does not
        # depend on how the caller spelt it.
        area = area.upper() if area.upper() in AREAS else area
        lo, hi = _utc(start), _end_utc(end)
        if hi <= lo:
            msg = "end must be after start"
            raise ValueError(msg)
        parts: list[pd.Series] = []
        chunks = year_chunks(lo, hi)
        for number, (chunk_lo, chunk_hi) in enumerate(chunks, start=1):
            params = {
                "documentType": "A44",
                "in_Domain": info.code,
                "out_Domain": info.code,
                "periodStart": _api_time(chunk_lo),
                "periodEnd": _api_time(chunk_hi),
            }
            try:
                part = parse_prices(self.raw(params))
            except NoMatchingDataError:
                _log.debug(
                    "%s: chunk %d of %d (%s to %s), no data",
                    area,
                    number,
                    len(chunks),
                    chunk_lo.date(),
                    chunk_hi.date(),
                )
                continue
            _log.debug(
                "%s: chunk %d of %d (%s to %s), %d prices",
                area,
                number,
                len(chunks),
                chunk_lo.date(),
                chunk_hi.date(),
                len(part),
            )
            parts.append(part)
        if not parts:
            msg = f"No day-ahead prices for {area} in [{lo}, {hi})."
            raise NoMatchingDataError(msg)
        prices: pd.Series = pd.concat(parts).sort_index()
        prices = prices[~prices.index.duplicated(keep="first")]
        prices = prices[(prices.index >= lo) & (prices.index < hi)]
        _log.info(
            "Fetched %d day-ahead prices for %s in %d chunk(s)",
            len(prices),
            area,
            len(chunks),
        )
        prices.attrs["area"] = area
        if tz:
            prices = prices.tz_convert(info.tz if tz == "local" else tz)
        return prices

    def _prices_spliced(
        self, start: str | pd.Timestamp, end: str | pd.Timestamp
    ) -> pd.Series:
        """
        Return German day-ahead prices across the 2018 zone split.

        Uses DE-AT-LU before 2018-10-01 and DE-LU after, so a 2015 to 2025 panel
        has one German series. The ``source`` attribute records the split date.

        Args:
            start (str | pd.Timestamp): Start of the range (naive means UTC).
            end (str | pd.Timestamp): End of the range: exclusive for a date or
                timestamp; a year, quarter or month covers that whole period.

        Returns:
            pd.Series: Prices named ``price`` with a UTC ``time`` index.
        """
        split = _utc(DE_LU_SPLIT)
        lo, hi = _utc(start), _end_utc(end)
        parts: list[pd.Series] = []
        if lo < split:
            parts.append(self._prices("DE_AT_LU", lo, min(hi, split)))
        if hi > split:
            parts.append(self._prices("DE_LU", max(lo, split), hi))
        prices: pd.Series = pd.concat(parts).sort_index()
        prices.attrs["area"] = "DE_LU"
        prices.attrs["source"] = f"DE_AT_LU before {DE_LU_SPLIT}, DE_LU after"
        return prices

    # -- public data methods -----------------------------------------------
    @overload
    def day_ahead_prices(
        self,
        area: str,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        *,
        tz: str | None = ...,
        tidy: Literal[False] = ...,
        as_polars: Literal[False] = ...,
    ) -> pd.Series: ...
    @overload
    def day_ahead_prices(
        self,
        area: str,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        *,
        tz: str | None = ...,
        tidy: Literal[True],
        as_polars: Literal[False] = ...,
    ) -> pd.DataFrame: ...
    @overload
    def day_ahead_prices(
        self,
        area: str,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        *,
        tz: str | None = ...,
        tidy: bool = ...,
        as_polars: Literal[True],
    ) -> pl.DataFrame: ...
    @overload
    def day_ahead_prices(
        self,
        area: str,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        *,
        tz: str | None = ...,
        tidy: bool = ...,
        as_polars: Literal[False] = ...,
    ) -> pd.Series | pd.DataFrame: ...
    @overload
    def day_ahead_prices(
        self,
        area: str,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        *,
        tz: str | None = ...,
        tidy: bool = ...,
        as_polars: bool = ...,
    ) -> pd.Series | pd.DataFrame | pl.DataFrame: ...
    def day_ahead_prices(  # ruff: ignore[too-many-arguments] - output switches are keyword-only
        self,
        area: str,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        *,
        tz: str | None = None,
        tidy: bool = False,
        as_polars: bool = False,
    ) -> pd.Series | pd.DataFrame | pl.DataFrame:
        """
        Return day-ahead prices (EUR/MWh) for one bidding zone over [start, end).

        Long ranges are split into yearly calls. Resolution follows the market:
        hourly until the 2025 switch to 15-minute products, 15-minute after.
        Chunks with no data are skipped.

        With ``tidy=True`` the result is a long DataFrame with exactly the
        columns ``date``, ``area``, ``value`` and ``unit`` (``"EUR/MWh"``),
        the shape shared by the other API wrappers. ``date`` is the start of
        each delivery period in **UTC, tz-naive**: the tz-aware index is
        converted to UTC and the zone dropped (``tz`` is ignored in that
        shape). ``area`` is the zone name (or EIC code) passed in.

        Args:
            area (str): A zone name from :data:`pyentsoe.AREAS` or an EIC code.
            start (str | pd.Timestamp): Start of the range (naive means UTC).
            end (str | pd.Timestamp): End of the range: exclusive for a date or
                timestamp; a year, quarter or month covers that whole period.
            tz (str | None): Time zone of the returned index. UTC if omitted;
                ``"local"`` uses the zone's own time.
            tidy (bool): Return the tidy long DataFrame described above.
            as_polars (bool): Return a polars DataFrame (needs the ``polars``
                extra). Without ``tidy`` its columns are ``time`` and ``price``.

        Returns:
            pd.Series | pd.DataFrame | pl.DataFrame: By default prices named
            ``price`` with a ``time`` index; the tidy DataFrame with ``tidy``;
            a polars DataFrame with ``as_polars``.
        """
        prices = self._prices(area, start, end, tz=tz)
        return _shape(prices, tidy=tidy, as_polars=as_polars)

    @overload
    def day_ahead_prices_spliced(
        self,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        *,
        tidy: Literal[False] = ...,
        as_polars: Literal[False] = ...,
    ) -> pd.Series: ...
    @overload
    def day_ahead_prices_spliced(
        self,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        *,
        tidy: Literal[True],
        as_polars: Literal[False] = ...,
    ) -> pd.DataFrame: ...
    @overload
    def day_ahead_prices_spliced(
        self,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        *,
        tidy: bool = ...,
        as_polars: Literal[True],
    ) -> pl.DataFrame: ...
    @overload
    def day_ahead_prices_spliced(
        self,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        *,
        tidy: bool = ...,
        as_polars: Literal[False] = ...,
    ) -> pd.Series | pd.DataFrame: ...
    @overload
    def day_ahead_prices_spliced(
        self,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        *,
        tidy: bool = ...,
        as_polars: bool = ...,
    ) -> pd.Series | pd.DataFrame | pl.DataFrame: ...
    def day_ahead_prices_spliced(
        self,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        *,
        tidy: bool = False,
        as_polars: bool = False,
    ) -> pd.Series | pd.DataFrame | pl.DataFrame:
        """
        Return German day-ahead prices across the 2018 zone split.

        Uses DE-AT-LU before 2018-10-01 and DE-LU after, so a 2015 to 2025 panel
        has one German series. The ``source`` attribute records the split date.
        In the tidy shape (see :meth:`day_ahead_prices`) ``area`` is ``DE_LU``
        throughout and ``date`` is UTC, tz-naive.

        Args:
            start (str | pd.Timestamp): Start of the range (naive means UTC).
            end (str | pd.Timestamp): End of the range: exclusive for a date or
                timestamp; a year, quarter or month covers that whole period.
            tidy (bool): Return the tidy long DataFrame.
            as_polars (bool): Return a polars DataFrame (needs the ``polars``
                extra).

        Returns:
            pd.Series | pd.DataFrame | pl.DataFrame: By default prices named
            ``price`` with a UTC ``time`` index; the tidy DataFrame with
            ``tidy``; a polars DataFrame with ``as_polars``.
        """
        prices = self._prices_spliced(start, end)
        return _shape(prices, tidy=tidy, as_polars=as_polars)

    # -- files and incremental updates -------------------------------------
    def _frame(
        self,
        area: str,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        *,
        tz: str | None = None,
        tidy: bool = False,
    ) -> pd.DataFrame:
        """
        Fetch prices as a pandas DataFrame, in the default or the tidy shape.

        Args:
            area (str): A zone name or EIC code; ``"DE_SPLICED"`` selects
                :meth:`day_ahead_prices_spliced`.
            start (str | pd.Timestamp): Start of the range (naive means UTC).
            end (str | pd.Timestamp): End of the range: exclusive for a date or
                timestamp; a year, quarter or month covers that whole period.
            tz (str | None): Index time zone of the default shape.
            tidy (bool): Return the tidy columns.

        Returns:
            pd.DataFrame: ``time`` and ``price`` columns, or the tidy columns.
        """
        if area.upper() == SPLICED_AREA:
            prices = self._prices_spliced(start, end)
            if tz:
                prices = prices.tz_convert(lookup("DE_LU").tz if tz == "local" else tz)
        else:
            prices = self._prices(area, start, end, tz=tz)
        return _to_tidy(prices) if tidy else _series_frame(prices)

    def to_parquet(
        self,
        path: str | Path,
        area: str,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        **kwargs: Any,
    ) -> Path:
        """
        Fetch day-ahead prices and write them to a Parquet file in one step.

        The default shape is written as ``time`` (tz-aware) and ``price``
        columns; ``tidy=True`` writes the tidy columns.

        Args:
            path (str | Path): Destination ``.parquet`` path.
            area (str): A zone name or EIC code; ``"DE_SPLICED"`` writes the
                German series spliced across the 2018 split.
            start (str | pd.Timestamp): Start of the range (naive means UTC).
            end (str | pd.Timestamp): End of the range: exclusive for a date or
                timestamp; a year, quarter or month covers that whole period.
            **kwargs (Any): ``tz`` and ``tidy``, as in :meth:`day_ahead_prices`.

        Returns:
            Path: The path that was written.
        """
        return write_parquet(self._frame(area, start, end, **kwargs), path)

    def new_observations(
        self,
        existing: pd.DataFrame | str | Path,
        area: str,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        *,
        include_revisions: bool = True,
        **kwargs: Any,
    ) -> pd.DataFrame:
        """
        Fetch only the prices missing from an already-extracted set.

        ``existing`` is a DataFrame or a CSV path in the same shape as the fetch
        (``time``/``price`` by default, the tidy columns with ``tidy=True``).
        Rows are matched on their key (the timestamp, plus ``area`` in the tidy
        shape); with ``include_revisions`` rows whose price changed are
        returned too. This is the file-free building block of
        :meth:`update_csv`.

        Args:
            existing (pd.DataFrame | str | Path): The prior extract or a CSV
                path; a missing file counts as empty.
            area (str): A zone name or EIC code (or ``"DE_SPLICED"``).
            start (str | pd.Timestamp): Start of the range (naive means UTC).
            end (str | pd.Timestamp): End of the range: exclusive for a date or
                timestamp; a year, quarter or month covers that whole period.
            include_revisions (bool): Also return prices that have changed.
            **kwargs (Any): ``tz`` and ``tidy``, as in :meth:`day_ahead_prices`.

        Returns:
            pd.DataFrame: The new (and revised) rows; empty when up to date.
        """
        fresh = self._frame(area, start, end, **kwargs)
        return new_rows(existing, fresh, include_revisions=include_revisions)

    def update_csv(
        self,
        path: str | Path,
        area: str,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        **kwargs: Any,
    ) -> pd.DataFrame:
        """
        Incrementally update a CSV of day-ahead prices.

        The first run writes the full extract. Later runs read the file, fetch
        the range again, upsert on the row key (timestamp, plus ``area`` in the
        tidy shape), overwrite revised prices, append new rows and keep stored
        rows outside the fetched range. If nothing changed the file is left
        untouched.

        Args:
            path (str | Path): The CSV to create or update in place.
            area (str): A zone name or EIC code (or ``"DE_SPLICED"``).
            start (str | pd.Timestamp): Start of the range (naive means UTC).
            end (str | pd.Timestamp): End of the range: exclusive for a date or
                timestamp; a year, quarter or month covers that whole period.
            **kwargs (Any): ``tz`` and ``tidy``, as in :meth:`day_ahead_prices`.

        Returns:
            pd.DataFrame: The new and revised rows (all rows on the first run);
            empty when the file was already up to date.
        """
        return update_csv_file(path, self._frame(area, start, end, **kwargs))


def _series_frame(prices: pd.Series) -> pd.DataFrame:
    """
    Turn a price series into a ``time``/``price`` DataFrame.

    Args:
        prices (pd.Series): Prices with a ``time`` index.

    Returns:
        pd.DataFrame: The index as a ``time`` column, then ``price``.
    """
    return prices.rename("price").rename_axis("time").reset_index()


def _to_tidy(prices: pd.Series) -> pd.DataFrame:
    """
    Reshape a price series into the tidy long format.

    Args:
        prices (pd.Series): Prices with a tz-aware ``time`` index and the zone
            in ``attrs["area"]``.

    Returns:
        pd.DataFrame: ``date`` (UTC, tz-naive), ``area``, ``value``, ``unit``.
    """
    index = pd.DatetimeIndex(prices.index)
    stamps = index.tz_convert("UTC").tz_localize(None) if index.tz else index
    frame = pd.DataFrame(
        {
            "date": stamps,
            "area": str(prices.attrs.get("area", "")),
            "value": prices.to_numpy(),
            "unit": PRICE_UNIT,
        }
    )
    return finish_tidy(frame, ["area"])


def _shape(
    prices: pd.Series, *, tidy: bool, as_polars: bool
) -> pd.Series | pd.DataFrame | pl.DataFrame:
    """
    Apply the opt-in ``tidy`` and ``as_polars`` switches to a price series.

    Args:
        prices (pd.Series): The fetched prices.
        tidy (bool): Reshape into the tidy long DataFrame.
        as_polars (bool): Convert the result to polars.

    Returns:
        pd.Series | pd.DataFrame | pl.DataFrame: The prices in the asked shape.
    """
    frame = _to_tidy(prices) if tidy else None
    if as_polars:
        return as_polars_frame(frame if frame is not None else _series_frame(prices))
    return frame if frame is not None else prices
