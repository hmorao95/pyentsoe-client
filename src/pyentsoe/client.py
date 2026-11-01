"""
A small client for the ENTSO-E Transparency Platform REST API.

The API (``https://web-api.tp.entsoe.eu/api``) needs a free personal token.
Register on the Transparency Platform, then ask for "Restful API access" by email
to ``transparency@entsoe.eu``. The token is read from the ``ENTSOE_API_TOKEN``
environment variable or passed to :class:`EntsoeClient`. It is sent as a query
parameter, so this module redacts it from every error message and log record
and never writes it to disk (cache files are keyed by query, not by token).
Requests go through a :class:`requests.Session`.
"""

from __future__ import annotations

import itertools
import logging
import os
import re
import time
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, overload

import pandas as pd
import requests

from pyentsoe._frames import as_polars as as_polars_frame
from pyentsoe._frames import finish_tidy, new_rows, update_csv_file, write_parquet
from pyentsoe.areas import DE_LU_SPLIT, lookup
from pyentsoe.exceptions import (
    EntsoeAuthError,
    EntsoeError,
    EntsoeHTTPError,
    NoMatchingDataError,
)
from pyentsoe.parse import parse_prices, raise_for_acknowledgement

if TYPE_CHECKING:
    import polars as pl

DEFAULT_BASE_URL = "https://web-api.tp.entsoe.eu/api"
TOKEN_ENV = "ENTSOE_API_TOKEN"  # ruff: ignore[hardcoded-password-string] - the variable name, not a token
_RETRY_CODES = (429, 500, 502, 503, 504)
_HTTP_BAD_REQUEST = 400
_HTTP_UNAUTHORIZED = 401

# Network failures worth another attempt: refused or dropped connections (which
# include connect timeouts), read timeouts and a body cut off mid-transfer.
_RETRYABLE_ERRORS = (
    requests.ConnectionError,
    requests.Timeout,
    requests.exceptions.ChunkedEncodingError,
)

# Sent by the session the client creates; a caller-supplied session keeps its
# own headers.
_USER_AGENT = "entsoe-api (+https://github.com/hmorao95/entsoe-api)"

# An ``end`` given as a bare year (``2023``), quarter (``2023-Q2``, ``2023Q2``)
# or month (``2023-06``) means the whole period; see ``_end_utc``.
_PERIOD = re.compile(r"\d{4}(?:-?[Qq][1-4]|-\d{2})?")

#: Unit of day-ahead prices (document type A44), used in the tidy shape.
PRICE_UNIT = "EUR/MWh"

#: Pseudo-area selecting :meth:`EntsoeClient.day_ahead_prices_spliced` in the
#: file writers and incremental updates.
SPLICED_AREA = "DE_SPLICED"

# The package logger. As a library it only emits records; the NullHandler keeps
# them silent until an application (or the CLI, see ``cli._configure_logging``)
# attaches a handler, e.g. ``logging.getLogger("pyentsoe").setLevel("DEBUG")``.
_log = logging.getLogger("pyentsoe")
_log.addHandler(logging.NullHandler())

# Matches the token's query parameter in a logged URL; group 1 keeps the name.
_TOKEN_PARAM = re.compile(r"(securityToken=)[^&\s\"']+")

# Tokens shorter than this are not registered for plain-text masking: replacing
# a tiny string everywhere would mangle unrelated text. Real ENTSO-E tokens are
# 36-character UUIDs, and the pattern above still masks short ones in URLs.
_MIN_SECRET_LENGTH = 8


class _RedactKeyFilter(logging.Filter):
    """
    Remove registered tokens from log records.

    The token travels in the query string. The client itself never logs it,
    but ``urllib3`` (under ``requests``) logs every request URL, query string
    included, at DEBUG on ``urllib3.connectionpool``, and retry details on
    ``urllib3.util.retry``. This filter sits on those loggers and on the
    package logger: any ``securityToken=<value>`` query parameter is masked by
    pattern, and every registered token is masked wherever it appears. Records
    are never dropped, only their text changes.
    """

    def __init__(self) -> None:
        """Start with no registered tokens."""
        super().__init__()
        self.secrets: set[str] = set()

    def filter(self, record: logging.LogRecord) -> bool:
        """
        Redact registered tokens from a record's message.

        Args:
            record (logging.LogRecord): The record about to be emitted.

        Returns:
            bool: Always ``True``: the record is kept, only its text changes.
        """
        message = record.getMessage()
        cleaned = _TOKEN_PARAM.sub(r"\1***", message)
        for secret in self.secrets:
            cleaned = cleaned.replace(secret, "***")
        if cleaned != message:
            # Freeze the cleaned text so later formatting cannot re-insert it.
            record.msg, record.args = cleaned, ()
        return True


# One filter instance for the process; every token a client uses is registered
# on it (see ``_register_secret``).
_REDACT_FILTER = _RedactKeyFilter()
for _name in ("urllib3.connectionpool", "urllib3.util.retry", "pyentsoe"):
    logging.getLogger(_name).addFilter(_REDACT_FILTER)


def _register_secret(token: str | None) -> None:
    """
    Register a token with the redaction filter.

    Args:
        token (str | None): The token to scrub from logs; ``None`` or a token
            shorter than ``_MIN_SECRET_LENGTH`` is ignored.
    """
    if token and len(token) >= _MIN_SECRET_LENGTH:
        _REDACT_FILTER.secrets.add(token)


def _utc(value: str | pd.Timestamp) -> pd.Timestamp:
    """
    Return a timestamp in UTC; naive input is read as UTC.

    Args:
        value (str | pd.Timestamp): A date, date-time or timestamp.

    Returns:
        pd.Timestamp: The same instant, timezone-aware in UTC.
    """
    stamp = pd.Timestamp(value)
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
    if isinstance(value, str) and _PERIOD.fullmatch(text := value.strip()):
        return _utc((pd.Period(text.upper()) + 1).start_time)
    return _utc(value)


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


class EntsoeClient:
    """
    Client for the ENTSO-E Transparency Platform.

    Every request goes through :meth:`raw`, which adds the token, reads and
    writes the optional cache, and retries transient failures. HTTP goes
    through a :class:`requests.Session`, created by the client or passed in.
    """

    def __init__(  # ruff: ignore[too-many-arguments] - networking settings are keyword-only knobs
        self,
        token: str | None = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        cache_dir: str | Path | None = None,
        timeout: float = 120,
        max_retries: int = 3,
        retry_backoff: float = 2.0,
        throttle: float = 0.2,
        session: requests.Session | None = None,
    ) -> None:
        """
        Create a client.

        Args:
            token (str | None): The API token. If omitted, ``ENTSOE_API_TOKEN`` is
                used. A missing token is an error only when a request is made.
            base_url (str): API root (``http`` or ``https``), overridable for
                testing.
            cache_dir (str | Path | None): If given, raw XML responses are cached
                there, one file per area and chunk.
            timeout (float): Seconds to wait for one response.
            max_retries (int): Retries for HTTP 429, 5xx and network errors.
            retry_backoff (float): Base of the exponential backoff, in seconds.
            throttle (float): Pause after each request, in seconds. The API
                allows 400 requests a minute; the default stays below that.
            session (requests.Session | None): A pre-configured session (for
                proxies, adapters or connection pooling), used exactly as
                passed, headers untouched. If omitted, the client creates one
                that sends the package's User-Agent.

        Raises:
            ValueError: If ``base_url`` is not an ``http`` or ``https`` URL.
        """
        self._token = token or os.environ.get(TOKEN_ENV)
        _register_secret(self._token)
        self.base_url = base_url.rstrip("/")
        if urllib.parse.urlsplit(self.base_url).scheme not in {"http", "https"}:
            msg = f"base_url must be an http(s) URL, got {base_url!r}"
            raise ValueError(msg)
        self.cache_dir = Path(cache_dir).expanduser() if cache_dir else None
        if self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.throttle = throttle
        if session is None:
            session = requests.Session()
            # Assign rather than ``setdefault``: a new session already carries
            # requests' own ``python-requests/x.y`` User-Agent.
            session.headers["User-Agent"] = _USER_AGENT
        self.session = session

    def __repr__(self) -> str:
        """
        Describe the client without revealing the token.

        Returns:
            str: The base URL and whether a token is set.
        """
        state = "set" if self._token else "missing"
        return f"EntsoeClient(base_url={self.base_url!r}, token={state})"

    # -- low level ---------------------------------------------------------
    def _redact(self, text: str) -> str:
        """
        Replace the token in a message with ``***``.

        Args:
            text (str): A message that may contain the request URL.

        Returns:
            str: The message without the token.
        """
        return text.replace(self._token, "***") if self._token else text

    def raw(self, params: dict[str, str], *, cache_key: str | None = None) -> bytes:
        """
        GET the API with ``params`` (token added here) and return the XML bytes.

        Args:
            params (dict[str, str]): Query parameters other than the token.
            cache_key (str | None): File stem for the cache; no caching if omitted.

        Returns:
            bytes: The response body.

        Raises:
            EntsoeAuthError: If no token is set.
        """
        if not self._token:
            msg = (
                f"No ENTSO-E token. Pass token=... or set the {TOKEN_ENV} environment "
                "variable (ask transparency@entsoe.eu for Restful API access)."
            )
            raise EntsoeAuthError(msg)
        cache_file = None
        if self.cache_dir and cache_key:
            cache_file = self.cache_dir / f"{cache_key}.xml"
            if cache_file.exists():
                _log.debug("Cache hit: %s", cache_file.name)
                return cache_file.read_bytes()
        query = {"securityToken": self._token, **params}
        # Log the parameters we chose, never the token.
        _log.debug("GET %s %s", self.base_url, urllib.parse.urlencode(params))
        payload = self._fetch(query)
        if cache_file is not None:
            cache_file.write_bytes(payload)
        return payload

    def _backoff(self, attempt: int, reason: str) -> None:
        """
        Sleep before retry number ``attempt + 1``, logging why at WARNING.

        Args:
            attempt (int): The zero-based attempt that just failed.
            reason (str): What went wrong, e.g. ``HTTP 503``.
        """
        delay = self.retry_backoff**attempt
        _log.warning(
            "%s; retrying in %.1fs (attempt %d of %d)",
            reason,
            delay,
            attempt + 2,
            self.max_retries + 1,
        )
        time.sleep(delay)

    def _fetch(self, query: dict[str, str]) -> bytes:
        """
        GET the base URL, retrying HTTP 429, 5xx and network errors.

        Args:
            query (dict[str, str]): The query parameters, token included.

        Returns:
            bytes: The response body.

        Raises:
            EntsoeAuthError: On HTTP 401.
            EntsoeHTTPError: On an HTTP error that retries did not fix.
            EntsoeError: On a network error that retries did not fix, or any
                other failure to send the request; the message has the token
                removed.
        """
        last: Exception | str | None = None
        for attempt in range(self.max_retries + 1):
            started = time.monotonic()
            try:
                response = self.session.get(
                    self.base_url, params=query, timeout=self.timeout
                )
            except _RETRYABLE_ERRORS as exc:
                if attempt < self.max_retries:
                    self._backoff(attempt, self._redact(f"Network error: {exc}"))
                    last = exc
                    continue
                msg = self._redact(f"ENTSO-E request failed: {exc}")
                raise EntsoeError(msg) from None
            except requests.RequestException as exc:
                msg = self._redact(f"ENTSO-E request failed: {exc}")
                raise EntsoeError(msg) from None
            status = response.status_code
            payload = response.content
            if status >= _HTTP_BAD_REQUEST:
                _log.debug("HTTP %s in %.2fs", status, time.monotonic() - started)
                if status == _HTTP_UNAUTHORIZED:
                    msg = "ENTSO-E rejected the token (HTTP 401)."
                    raise EntsoeAuthError(msg)
                if status == _HTTP_BAD_REQUEST and payload:
                    raise_for_acknowledgement(payload)
                if status in _RETRY_CODES and attempt < self.max_retries:
                    self._backoff(attempt, f"HTTP {status}")
                    last = f"HTTP {status}"
                    continue
                msg = f"ENTSO-E returned HTTP {status}"
                raise EntsoeHTTPError(msg)
            _log.debug(
                "HTTP %s in %.2fs, %d bytes",
                status,
                time.monotonic() - started,
                len(payload),
            )
            if self.throttle:
                _log.debug("Throttling: sleeping %.3fs", self.throttle)
                time.sleep(self.throttle)
            return payload
        msg = self._redact(f"ENTSO-E request failed after retries: {last}")
        raise EntsoeError(msg)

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
            key = f"A44_{info.code}_{_api_time(chunk_lo)}_{_api_time(chunk_hi)}"
            try:
                part = parse_prices(self.raw(params, cache_key=key))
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
        if area == SPLICED_AREA:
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
