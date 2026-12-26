"""
This module provides a small client for the ENTSO-E Transparency Platform REST API.

The API (``https://web-api.tp.entsoe.eu/api``) needs a free personal token.
Register on the Transparency Platform, then ask for "Restful API access" by email
to ``transparency@entsoe.eu``. The token is read from the ``ENTSOE_API_TOKEN``
environment variable or passed to :class:`EntsoeClient`. It is sent as a query
parameter, so this module redacts it from every error message and log record
and never writes it to disk.
Requests go through a :class:`requests.Session`, by way of wrapkit's
:class:`~wrapkit.client.BaseClient`.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import contextlib  # For giving dates that cannot be read one message
import dataclasses  # For copying the retry policy with new values
import datetime as dt  # For recognising a date object
import itertools  # For pairing the yearly chunk edges
import math  # For an unbounded maximum wait
import numbers  # For telling a year given as a number from a decimal one
import os  # For the token in the environment
import re  # For the pattern of a day in figures
import urllib.parse  # For checking and splitting the base URL
from pathlib import Path  # For the output paths
from typing import (
    TYPE_CHECKING,  # For imports needed only by the type checker
    Any,  # For loose parameter and keyword types
    Literal,  # For the tidy and as_polars overload flags
    overload,  # For the signatures per output shape
    override,  # For marking the BaseClient hooks
)

import pandas as pd  # For timestamps and the price series
import requests  # For the session and transport errors
from wrapkit.client import BaseClient  # For the shared HTTP client base
from wrapkit.frames import period_end, period_start  # For period labels as bounds
from wrapkit.http import (
    RateLimit,  # For the published request limit
    RateLimitError,  # For refusing a throttle faster than the limit
    RetryPolicy,  # For the retry rules
)
from wrapkit.log import package_logger  # For the package's logger

from pyentsoe._frames import as_polars as as_polars_frame  # For the polars conversion
from pyentsoe._frames import (
    check_writable,  # For refusing a Parquet file before a download
    finish_tidy,  # For the tidy layout
    new_rows,  # For the rows missing from an extract
    update_csv_file,  # For upserting into the CSV
    write_parquet,  # For writing the Parquet file
)
from pyentsoe.areas import (
    DE_LU_SPLIT,  # For the date of the German zone split
    lookup,  # For resolving a zone name or code
)
from pyentsoe.exceptions import (
    EntsoeAuthError,  # For a missing or rejected token
    EntsoeError,  # For the package's base error
    EntsoeHTTPError,  # For HTTP errors retries did not fix
    EntsoeRateLimitError,  # For HTTP 429 answers
    NoMatchingDataError,  # For chunks with no data
)
from pyentsoe.parse import (
    parse_price_table,  # For parsing each chunk's XML
    plain_prices,  # For the prices without their currency
    raise_for_acknowledgement,  # For the error in an HTTP error body
)

if TYPE_CHECKING:
    from collections.abc import Callable  # For the type of the date readers

    import polars as pl  # For the polars return types
    from wrapkit.http import GiveUpEvent, RetryEvent  # For the retry hooks' event types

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


# Network failures worth another attempt: refused or dropped connections (which
# include connect timeouts and failed certificate checks), read timeouts and a
# body cut off mid-transfer.
_RETRYABLE_ERRORS = (
    requests.ConnectionError,
    requests.Timeout,
    requests.exceptions.ChunkedEncodingError,
)

# HTTP 5xx and the network errors above are retried; HTTP 429 never is, and a
# numeric ``Retry-After`` is read on a 503 only. Retry number ``k + 1`` waits
# ``growth ** k`` seconds (``growth`` is the client's ``retry_backoff``: 1, 2,
# 4, ... by default; below 1 the waits shrink), with no cap and no jitter. A
# 503's ``Retry-After`` is the shortest wait; one longer than
# ``max_retry_after`` (120 s) ends the retries.
_RETRY_POLICY = RetryPolicy(
    max_retries=3,
    statuses=_RETRY_CODES,
    retry_after_statuses=frozenset({503}),
    backoff=1.0,
    growth=2.0,
    jitter=False,
    max_wait=math.inf,
    retry_after_floor=True,
    transport_errors=_RETRYABLE_ERRORS,
    retry_certificate_errors=True,
)

# Carried by every session the client creates, and sent in place of requests'
# default on a caller's session; a User-Agent of the caller's own is kept.
_USER_AGENT = "pyentsoe-client (+https://github.com/hmorao95/pyentsoe-client)"

#: Pseudo-area selecting :meth:`EntsoeClient.day_ahead_prices_spliced` in the
#: file writers and incremental updates.
SPLICED_AREA = "DE_SPLICED"

# The package logger. As a library it only emits records; its NullHandler keeps
# them silent until an application (or the CLI, see ``cli._configure_logging``)
# attaches a handler, e.g. ``logging.getLogger("pyentsoe").setLevel("DEBUG")``.
_log = package_logger("pyentsoe")


# A day in figures with the year last, such as 01/11/2026.
_YEAR_LAST = re.compile(r"(\d{1,2})[/. -](\d{1,2})[/. -](\d{4})(?!\d)")
_MONTHS = 12

# pandas reads some text, such as "06.2024", as a day in the year 1.
_FIRST_YEAR = 1900


def _unclear(value: object) -> bool:
    """
    This function tells whether a date can be read as more than one.

    Args:
        value (object): A ``start`` or ``end`` that is not a date object.

    Returns:
        bool: ``True`` for a day whose figures could be day or month first
        (``01/11/2026``, but not ``25/12/2026`` or ``05/05/2026``), for figures
        without a year in four digits (``01/11/26``, ``12:00``), and for a
        decimal number: 2024.10 is the number 2024.1.
    """
    if isinstance(value, numbers.Real) and not isinstance(value, numbers.Integral):
        return True
    text = str(value).strip()
    if not (figures := _YEAR_LAST.match(text)):
        return bool(re.search(r"\d", text)) and not re.search(r"\d{4}", text)
    first, second = int(figures[1]), int(figures[2])
    return first != second and max(first, second) <= _MONTHS


def _year_first(text: str) -> str:
    """
    This function writes a day in figures with the year last as ``2026-12-25``.

    wrapkit's readers get the day in ISO form, so the result does not depend on
    how the installed version reads other forms.

    Args:
        text (str): A date that :func:`_unclear` lets pass.

    Returns:
        str: The day in ISO form, with any time after it; other text unchanged.
    """
    if not (figures := _YEAR_LAST.match(text)):
        return text
    day, month = int(figures[1]), int(figures[2])
    if month > _MONTHS:  # month first, as in 12/25/2026
        day, month = month, day
    return f"{figures[3]}-{month:02}-{day:02}{text[figures.end() :]}"


def _instant(value: object, read: Callable[[str], pd.Timestamp]) -> pd.Timestamp:
    """
    This function returns a ``start`` or ``end`` argument as an instant in UTC.

    Args:
        value (object): A date object, or anything whose text is a date or a
            period: the number 2025 is the year, as ``"2025"`` is.
        read (Callable[[str], pd.Timestamp]): Reads the text of ``value``.

    Returns:
        pd.Timestamp: The instant, timezone-aware in UTC; naive input is read
        as UTC.

    Raises:
        ValueError: If ``value`` is no date, or can be read as more than one.
    """
    stamp: pd.Timestamp | None = None
    if isinstance(value, dt.date):  # a datetime or a Timestamp too
        stamp = pd.Timestamp(value)
    elif value is not None and not _unclear(value):
        with contextlib.suppress(ValueError):  # the message below says what to write
            stamp = read(_year_first(str(value).strip()))
    if stamp is None or pd.isna(stamp) or stamp.year < _FIRST_YEAR:
        msg = (
            f"Cannot tell which date {value!r} is. Write a day as 2026-11-01, a month "
            "as 2026-11, a quarter as 2026-Q4 and a year as 2026."
        )
        raise ValueError(msg)
    return stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")


def _utc(value: str | pd.Timestamp) -> pd.Timestamp:
    """
    This function returns a timestamp in UTC; naive input is read as UTC.

    Text at year, quarter or month precision (``"2024"``, ``"2024-Q2"``,
    ``"2024-06"`` or ``"202406"``) is the first instant of that period, the
    same labels :func:`_end_utc` accepts.

    Args:
        value (str | pd.Timestamp): A period label, date, date-time or
            timestamp.

    Returns:
        pd.Timestamp: The same instant, timezone-aware in UTC.
    """
    return _instant(value, period_start)


def _end_utc(value: str | pd.Timestamp) -> pd.Timestamp:
    """
    This function returns the exclusive UTC upper bound for an ``end`` argument.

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
    return _instant(value, period_end)


def _api_time(stamp: pd.Timestamp) -> str:
    """
    This function formats a timestamp the way the API's ``periodStart``/``periodEnd`` expect.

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
    This function splits [start, end) at UTC new years; the API serves at most one year per call.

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
    This class is the client for the ENTSO-E Transparency Platform.

    Every request goes through :meth:`raw`, which adds the token. The session,
    User-Agent, timeout, throttle, retries and token masking come from
    :class:`wrapkit.client.BaseClient`; HTTP goes through a
    :class:`requests.Session`, created by the client or passed in.
    """

    distribution = "pyentsoe-client"
    project_url = "https://github.com/hmorao95/pyentsoe-client"
    default_base_url = DEFAULT_BASE_URL
    default_timeout = 120.0
    rate_limit = RATE_LIMIT
    retry_policy = _RETRY_POLICY
    logger = _log
    error_class = EntsoeError
    key_env = TOKEN_ENV
    key_params = ("securityToken",)
    missing_key_message = (
        f"No ENTSO-E token. Pass token=... or set the {TOKEN_ENV} environment "
        "variable (ask transparency@entsoe.eu for Restful API access)."
    )
    # The answers are XML, read as bytes; their encoding is left alone.
    response_encoding = None
    # A caller's session keeps its own User-Agent; the session the client
    # creates carries it in its headers.
    force_user_agent = False
    session_user_agent = True
    # max_retries and retry_backoff can be changed after construction.
    live_retry_policy = True

    def __init__(  # ruff: ignore[too-many-parameters] - networking settings are keyword-only knobs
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
        This method creates a client.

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
            ValueError: If ``base_url`` is not an ``http`` or ``https`` URL,
                or ``retry_backoff`` is not a positive number.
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
        # Read by _retry_policy, for every request (live_retry_policy).
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        super().__init__(
            api_key=token,
            base_url=root,
            timeout=timeout,
            session=session,
            requests_per_second=1.0 / throttle if throttle else None,
        )
        self.throttle = self._throttle.interval

    # -- settings ------------------------------------------------------------
    @override
    def _resolve_key(self, api_key: str | None) -> str | None:
        """
        This method returns the token: the one given, else ``ENTSOE_API_TOKEN``.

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
        This method returns the package's User-Agent, ``pyentsoe-client (+<project URL>)``.

        Returns:
            str: The User-Agent sent unless a caller's session has its own.
        """
        return _USER_AGENT

    @override
    def _throttle_key(self) -> str:
        """
        This method returns the key the throttle shares its request history under.

        Returns:
            str: The base URL's network location (host and any port), so
            clients of one API host share one budget.
        """
        return urllib.parse.urlsplit(self.base_url).netloc

    @override
    def _retry_policy(self) -> RetryPolicy:
        """
        This method returns the retry rules for the current ``max_retries`` and ``retry_backoff``.

        Returns:
            RetryPolicy: HTTP 500, 502, 503 and 504 and network errors are
            retried up to ``max_retries`` times, retry number ``k + 1``
            waiting ``retry_backoff ** k`` seconds, or a 503's numeric
            ``Retry-After`` if that is longer.

        Raises:
            ValueError: If ``retry_backoff`` is not a positive number.
        """
        if not self.retry_backoff > 0:
            msg = f"retry_backoff must be positive, got {self.retry_backoff!r}"
            raise ValueError(msg)
        return dataclasses.replace(
            _RETRY_POLICY, max_retries=self.max_retries, growth=self.retry_backoff
        )

    @override
    def _repr_fields(self) -> dict[str, object]:
        """
        This method returns what ``repr`` shows: the base URL, whether a token is set, the timeout.

        Returns:
            dict[str, object]: ``base_url``, then ``api_key`` (``set`` or
            ``unset``, never the token) and ``timeout``.
        """
        return {"base_url": self.base_url, **super()._repr_fields()}

    # -- low level -----------------------------------------------------------
    def raw(self, params: dict[str, str]) -> bytes:
        """
        This method sends a GET to the API with ``params`` (token added here) and returns the XML bytes.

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
            EntsoeAuthError: If no token is set, or on HTTP 401. A client that
                replays a wrapkit snapshot sends nothing and needs no token.
        """
        try:
            token = self._require_key()
        except EntsoeError as exc:
            raise EntsoeAuthError(str(exc)) from None
        query = {"securityToken": token, **params}
        resp = self._send("GET", self.base_url, params=query)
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
        This method logs a request at DEBUG: the method, the base URL and the parameters we chose.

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
    def _describe_answer(
        self, resp: requests.Response, label: str, seconds: float
    ) -> str:
        """
        This method returns the DEBUG answer line: its status, timing and, on success, its size.

        Args:
            resp (requests.Response): The answer.
            label (str): The request's name (not logged).
            seconds (float): Seconds the attempt took.

        Returns:
            str: ``HTTP <status> in <s>s``, then ``, <n> bytes`` on success.
        """
        del label
        status = resp.status_code
        if status >= _HTTP_BAD_REQUEST:
            return f"HTTP {status} in {seconds:.2f}s"
        return f"HTTP {status} in {seconds:.2f}s, {len(resp.content)} bytes"

    @override
    def _on_retry(self, event: RetryEvent) -> None:
        """
        This method logs a retry at WARNING: ``<reason>; retrying in <s>s (attempt <n> of <total>)``.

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
        This method logs nothing for a ``Retry-After`` too long to wait out.

        The answer then goes to :meth:`_check`, which raises
        :class:`EntsoeHTTPError`.

        Args:
            event (GiveUpEvent): The header and the seconds read from it.
        """
        del event

    @override
    def _no_attempts(self, label: str) -> Exception:
        """
        This method returns the error for a negative ``max_retries``: no request is sent.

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
        This method returns the error for a network failure that retries did not fix.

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
        This method raises the package's error for an HTTP error answer.

        Args:
            resp (requests.Response): The final answer.
            label (str): The request's name (unused).

        Raises:
            EntsoeAuthError: On HTTP 401.
            EntsoeRateLimitError: On HTTP 429 (the token is banned for about
                10 minutes).
            EntsoeError: On a 400 whose body is an acknowledgement document,
                with its text (:class:`NoMatchingDataError` for no data).
            EntsoeHTTPError: On any other HTTP error.
        """
        del label
        status = resp.status_code
        if status < _HTTP_BAD_REQUEST:
            return
        if status == _HTTP_UNAUTHORIZED:
            msg = "ENTSO-E rejected the token (HTTP 401)."
            raise EntsoeAuthError(msg)
        if status == _HTTP_BAD_REQUEST and resp.content:
            try:
                raise_for_acknowledgement(resp.content)
            except EntsoeError as exc:
                exc.args = (self._mask(str(exc)),)  # its text may quote the request
                raise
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
    ) -> pd.DataFrame:
        """
        This method returns day-ahead prices and their currency for one bidding zone over [start, end).

        Long ranges are split into yearly calls. Resolution follows the market:
        hourly until the 2025 switch to 15-minute products, 15-minute after.
        Chunks with no data are skipped. Any other error in a chunk is raised,
        and the chunks fetched before it are lost.

        Args:
            area (str): A zone name from :data:`pyentsoe.AREAS` or an EIC code.
            start (str | pd.Timestamp): Start of the range (naive means UTC).
            end (str | pd.Timestamp): End of the range: exclusive for a date or
                timestamp; a year, quarter or month covers that whole period.
            tz (str | None): Time zone of the returned index. UTC if omitted;
                ``"local"`` uses the zone's own time.

        Returns:
            pd.DataFrame: The columns ``price`` and ``currency`` with a
            ``time`` index.

        Raises:
            ValueError: If ``end`` is not after ``start``.
            NoMatchingDataError: If every chunk is empty.
            EntsoeError: If a chunk failed or was refused.
        """
        info = lookup(area)
        # The name or code in upper case, so the tidy ``area`` key does not
        # depend on how the caller spelt it.
        area = area.upper()
        lo, hi = _utc(start), _end_utc(end)
        if hi <= lo:
            msg = "end must be after start"
            raise ValueError(msg)
        parts: list[pd.DataFrame] = []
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
                part = parse_price_table(self.raw(params), area)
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
            except EntsoeError as exc:
                exc.args = (self._mask(str(exc)),)  # its text may quote the request
                if number > 1:
                    _log.warning(
                        "%s: chunk %d of %d (%s to %s) failed; the years fetched "
                        "before it are not kept",
                        area,
                        number,
                        len(chunks),
                        chunk_lo.date(),
                        chunk_hi.date(),
                    )
                raise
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
        prices: pd.DataFrame = pd.concat(parts).sort_index()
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
    ) -> pd.DataFrame:
        """
        This method returns German day-ahead prices and their currency across the 2018 zone split.

        Uses DE-AT-LU before 2018-10-01 and DE-LU after, so a 2015 to 2025 panel
        has one German series. The ``source`` attribute records the split date.

        Args:
            start (str | pd.Timestamp): Start of the range (naive means UTC).
            end (str | pd.Timestamp): End of the range: exclusive for a date or
                timestamp; a year, quarter or month covers that whole period.

        Returns:
            pd.DataFrame: The columns ``price`` and ``currency`` with a UTC
            ``time`` index.
        """
        split = _utc(DE_LU_SPLIT)
        lo, hi = _utc(start), _end_utc(end)
        parts: list[pd.DataFrame] = []
        if lo < split:
            parts.append(self._prices("DE_AT_LU", lo, min(hi, split)))
        if hi > split:
            parts.append(self._prices("DE_LU", max(lo, split), hi))
        prices: pd.DataFrame = pd.concat(parts).sort_index()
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
    def day_ahead_prices(  # ruff: ignore[too-many-parameters] - output switches are keyword-only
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
        This method returns day-ahead prices for one bidding zone over [start, end).

        Long ranges are split into yearly calls. Resolution follows the market:
        hourly until the 2025 switch to 15-minute products, 15-minute after.
        Chunks with no data are skipped.

        Prices are per MWh in the currency ENTSO-E published them in: EUR for
        most zones, the zone's own currency for some zones and years. They are
        never converted. The plain series carries no unit, so a
        ``UserWarning`` names the currency when it is not EUR.

        With ``tidy=True`` the result is a long DataFrame with exactly the
        columns ``date``, ``area``, ``value`` and ``unit`` (``"EUR/MWh"``, or
        another currency per MWh, row by row), the shape shared by the other API wrappers. ``date`` is the start of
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
        This method returns German day-ahead prices across the 2018 zone split.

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
        This method fetches prices as a pandas DataFrame, in the default or the tidy shape.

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
        This method fetches day-ahead prices and writes them to a Parquet file in one step.

        The default shape is written as ``time`` (tz-aware) and ``price``
        columns; ``tidy=True`` writes the tidy columns. An existing file is
        replaced once the new one is complete. A read-only or locked one raises
        ``PermissionError`` before anything is fetched.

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
        check_writable(Path(path))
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
        This method fetches only the prices missing from an already-extracted set.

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
        This method updates a CSV of day-ahead prices incrementally.

        The first run writes the full extract. Later runs read the file, fetch
        the range again, upsert on the row key (timestamp, plus ``area`` in the
        tidy shape), overwrite revised prices, append new rows and keep stored
        rows outside the fetched range. If nothing changed the file is left
        untouched. Keep one file per bidding zone in the default shape, or use
        ``tidy=True`` for several zones in one file: the default shape does not
        name the zone, so a second one replaces the prices of the first.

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


def _series_frame(prices: pd.DataFrame) -> pd.DataFrame:
    """
    This function turns fetched prices into a ``time``/``price`` DataFrame.

    Args:
        prices (pd.DataFrame): The columns ``price`` and ``currency`` with a
            ``time`` index.

    Returns:
        pd.DataFrame: The index as a ``time`` column, then ``price``.
    """
    return plain_prices(prices).rename_axis("time").reset_index()


def _to_tidy(prices: pd.DataFrame) -> pd.DataFrame:
    """
    This function reshapes fetched prices into the tidy long format.

    Args:
        prices (pd.DataFrame): The columns ``price`` and ``currency`` with a
            tz-aware ``time`` index and the zone in ``attrs["area"]``.

    Returns:
        pd.DataFrame: ``date`` (UTC, tz-naive), ``area``, ``value``, ``unit``.
    """
    index = pd.DatetimeIndex(prices.index)
    stamps = index.tz_convert("UTC").tz_localize(None) if index.tz else index
    frame = pd.DataFrame(
        {
            "date": stamps,
            "area": str(prices.attrs.get("area", "")),
            "value": prices["price"].to_numpy(),
            "unit": (prices["currency"] + "/MWh").to_numpy(),
        }
    )
    return finish_tidy(frame, ["area"])


def _shape(
    prices: pd.DataFrame, *, tidy: bool, as_polars: bool
) -> pd.Series | pd.DataFrame | pl.DataFrame:
    """
    This function applies the opt-in ``tidy`` and ``as_polars`` switches to fetched prices.

    Args:
        prices (pd.DataFrame): The columns ``price`` and ``currency`` with a
            ``time`` index.
        tidy (bool): Reshape into the tidy long DataFrame.
        as_polars (bool): Convert the result to polars.

    Returns:
        pd.Series | pd.DataFrame | pl.DataFrame: The prices in the asked shape.
    """
    frame = _to_tidy(prices) if tidy else None
    if as_polars:
        return as_polars_frame(frame if frame is not None else _series_frame(prices))
    return frame if frame is not None else plain_prices(prices)
