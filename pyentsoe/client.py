"""A small client for the ENTSO-E Transparency Platform REST API.

The API (``https://web-api.tp.entsoe.eu/api``) needs a free personal token. Register on
the Transparency Platform, then ask for "Restful API access" by email to
``transparency@entsoe.eu``. The token is read from the ``ENTSOE_API_TOKEN``
environment variable or passed to :class:`EntsoeClient`. It is sent as a query
parameter, so this module redacts it from every error message and never writes it to
disk (cache files are keyed by query, not by token).
"""

from __future__ import annotations

import os
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import pandas as pd

from .areas import DE_LU_SPLIT, lookup
from .exceptions import EntsoeAuthError, EntsoeError, EntsoeHTTPError, NoMatchingDataError
from .parse import check_acknowledgement, parse_prices

DEFAULT_BASE_URL = "https://web-api.tp.entsoe.eu/api"
TOKEN_ENV = "ENTSOE_API_TOKEN"
_RETRY_CODES = (429, 500, 502, 503, 504)


def _utc(value: str | pd.Timestamp) -> pd.Timestamp:
    """A timestamp in UTC; naive input is read as UTC."""
    stamp = pd.Timestamp(value)
    return stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")


def _api_time(stamp: pd.Timestamp) -> str:
    return stamp.strftime("%Y%m%d%H%M")


def year_chunks(start: pd.Timestamp, end: pd.Timestamp) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    """Split [start, end) at UTC new years; the API serves at most one year per call."""
    edges = [start]
    year = start.year + 1
    while (boundary := pd.Timestamp(f"{year}-01-01", tz="UTC")) < end:
        edges.append(boundary)
        year += 1
    edges.append(end)
    return list(zip(edges[:-1], edges[1:], strict=True))


class EntsoeClient:
    """Client for the ENTSO-E Transparency Platform.

    Parameters
    ----------
    token:
        The API token. If omitted, ``ENTSOE_API_TOKEN`` is used. A missing token is an
        error only when a request is made.
    base_url:
        API root, overridable for testing.
    cache_dir:
        If given, raw XML responses are cached there, one file per area and chunk.
    timeout, max_retries, retry_backoff, throttle:
        Networking settings. Retries cover HTTP 429 and 5xx with exponential backoff.
        The API allows 400 requests a minute; the default throttle stays below that.
    """

    def __init__(
        self,
        token: str | None = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        cache_dir: str | Path | None = None,
        timeout: float = 120,
        max_retries: int = 3,
        retry_backoff: float = 2.0,
        throttle: float = 0.2,
    ) -> None:
        self._token = token or os.environ.get(TOKEN_ENV)
        self.base_url = base_url.rstrip("/")
        self.cache_dir = Path(cache_dir).expanduser() if cache_dir else None
        if self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.throttle = throttle

    def __repr__(self) -> str:
        state = "set" if self._token else "missing"
        return f"EntsoeClient(base_url={self.base_url!r}, token={state})"

    # -- low level ---------------------------------------------------------
    def _redact(self, text: str) -> str:
        return text.replace(self._token, "***") if self._token else text

    def raw(self, params: dict[str, str], *, cache_key: str | None = None) -> bytes:
        """GET the API with ``params`` (token added here) and return the XML bytes."""
        if not self._token:
            raise EntsoeAuthError(
                f"No ENTSO-E token. Pass token=... or set the {TOKEN_ENV} environment "
                "variable (ask transparency@entsoe.eu for Restful API access)."
            )
        cache_file = None
        if self.cache_dir and cache_key:
            cache_file = self.cache_dir / f"{cache_key}.xml"
            if cache_file.exists():
                return cache_file.read_bytes()
        query = urllib.parse.urlencode({"securityToken": self._token, **params})
        request = urllib.request.Request(f"{self.base_url}?{query}")
        payload = self._fetch(request)
        if cache_file is not None:
            cache_file.write_bytes(payload)
        return payload

    def _fetch(self, request: urllib.request.Request) -> bytes:
        last: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    payload = response.read()
                if self.throttle:
                    time.sleep(self.throttle)
                return payload
            except urllib.error.HTTPError as exc:
                body = exc.read()
                if exc.code == 401:
                    raise EntsoeAuthError("ENTSO-E rejected the token (HTTP 401).") from None
                if exc.code == 400 and body:
                    # Bad queries and empty results come back as an acknowledgement.
                    try:
                        root = ET.fromstring(body)
                    except ET.ParseError:
                        root = None
                    if root is not None:
                        check_acknowledgement(root)
                if exc.code in _RETRY_CODES and attempt < self.max_retries:
                    time.sleep(self.retry_backoff**attempt)
                    last = exc
                    continue
                raise EntsoeHTTPError(f"ENTSO-E returned HTTP {exc.code}") from None
            except urllib.error.URLError as exc:
                if attempt < self.max_retries:
                    time.sleep(self.retry_backoff**attempt)
                    last = exc
                    continue
                raise EntsoeError(self._redact(f"ENTSO-E request failed: {exc.reason}")) from None
        raise EntsoeError(self._redact(f"ENTSO-E request failed after retries: {last}"))

    # -- day-ahead prices --------------------------------------------------
    def day_ahead_prices(
        self,
        area: str,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        *,
        tz: str | None = None,
    ) -> pd.Series:
        """Day-ahead prices (EUR/MWh) for one bidding zone over [start, end).

        Long ranges are split into yearly calls. Resolution follows the market: hourly
        until the 2025 switch to 15-minute products, 15-minute after. Chunks with no
        data are skipped; if every chunk is empty, :class:`NoMatchingDataError` is
        raised. The index is UTC unless ``tz`` is given ("local" uses the zone's time).
        """
        info = lookup(area)
        lo, hi = _utc(start), _utc(end)
        if hi <= lo:
            raise ValueError("end must be after start")
        parts = []
        for chunk_lo, chunk_hi in year_chunks(lo, hi):
            params = {
                "documentType": "A44",
                "in_Domain": info.code,
                "out_Domain": info.code,
                "periodStart": _api_time(chunk_lo),
                "periodEnd": _api_time(chunk_hi),
            }
            key = f"A44_{info.code}_{_api_time(chunk_lo)}_{_api_time(chunk_hi)}"
            try:
                parts.append(parse_prices(self.raw(params, cache_key=key)))
            except NoMatchingDataError:
                continue
        if not parts:
            raise NoMatchingDataError(f"No day-ahead prices for {area} in [{lo}, {hi}).")
        prices = pd.concat(parts).sort_index()
        prices = prices[~prices.index.duplicated(keep="first")]
        prices = prices[(prices.index >= lo) & (prices.index < hi)]
        prices.attrs["area"] = area
        if tz:
            prices = prices.tz_convert(info.tz if tz == "local" else tz)
        return prices

    def day_ahead_prices_spliced(
        self, start: str | pd.Timestamp, end: str | pd.Timestamp
    ) -> pd.Series:
        """German day-ahead prices across the 2018 zone split.

        Uses DE-AT-LU before 2018-10-01 and DE-LU after, so a 2015 to 2025 panel has
        one German series. The ``source`` attribute records the split date.
        """
        split = _utc(DE_LU_SPLIT)
        lo, hi = _utc(start), _utc(end)
        parts = []
        if lo < split:
            parts.append(self.day_ahead_prices("DE_AT_LU", lo, min(hi, split)))
        if hi > split:
            parts.append(self.day_ahead_prices("DE_LU", max(lo, split), hi))
        prices = pd.concat(parts).sort_index()
        prices.attrs["area"] = "DE_LU"
        prices.attrs["source"] = f"DE_AT_LU before {DE_LU_SPLIT}, DE_LU after"
        return prices
