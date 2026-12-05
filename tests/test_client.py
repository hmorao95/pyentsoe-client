"""
Offline tests for :mod:`pyentsoe`.

The network is replaced by canned XML documents: an autouse ``responses`` mock
intercepts every ``requests`` call (an unregistered URL fails), so every code
path down to the session runs for real and no test ever calls the API.
"""

from __future__ import annotations

import json
import logging
import os
import runpy
import sys
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING, Any

import colorlog
import fire
import pandas as pd
import pytest
import requests
import responses

import pyentsoe
from pyentsoe import (
    EntsoeAuthError,
    EntsoeClient,
    EntsoeError,
    EntsoeHTTPError,
    EntsoeRateLimitError,
    NoMatchingDataError,
    RateLimitError,
    cli,
    lookup,
    parse_prices,
)
from pyentsoe import client as client_module
from pyentsoe._frames import finish_tidy  # ruff: ignore[import-private-name] - tests exercise the helper directly
from pyentsoe.client import year_chunks
from pyentsoe.parse import resolution_to_offset

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

#: A canned answer: an HTTP status and body, or an exception to raise.
Outcome = tuple[int, bytes] | Exception

NS = "urn:iec62325.351:tc57wg16:451-3:publicationdocument:7:3"
FAKE_TOKEN = "00000000-test-token-0000-000000000000"  # ruff: ignore[hardcoded-password-string] - a dummy token for the fakes
ROOT = Path(__file__).resolve().parents[1]


def period(
    start: str, end: str, resolution: str, points: list[tuple[int, float]]
) -> str:
    """Build a ``<Period>`` element with the given points."""
    body = "".join(
        f"<Point><position>{p}</position><price.amount>{v}</price.amount></Point>"
        for p, v in points
    )
    return (
        f"<Period><timeInterval><start>{start}</start><end>{end}</end></timeInterval>"
        f"<resolution>{resolution}</resolution>{body}</Period>"
    )


def document(*series: str) -> bytes:
    """Wrap time series in a publication market document."""
    inner = "".join(series)
    return f'<Publication_MarketDocument xmlns="{NS}">{inner}</Publication_MarketDocument>'.encode()


def time_series(*periods: str, sequence: int | None = None) -> str:
    """Build a ``<TimeSeries>``, optionally with a classification sequence."""
    seq = (
        ""
        if sequence is None
        else f"<classificationSequence_AttributeInstanceComponent.position>{sequence}"
        "</classificationSequence_AttributeInstanceComponent.position>"
    )
    return f"<TimeSeries>{seq}<curveType>A03</curveType>{''.join(periods)}</TimeSeries>"


ACK_999 = (
    b'<Acknowledgement_MarketDocument xmlns="urn:iec62325.351:tc57wg16:451-1:'
    b'acknowledgementdocument:7:0"><Reason><code>999</code>'
    b"<text>No matching data found</text></Reason></Acknowledgement_MarketDocument>"
)
ACK_OTHER = (
    b"<Acknowledgement_MarketDocument><Reason><code>B11</code>"
    b"<text>Bad domain</text></Reason></Acknowledgement_MarketDocument>"
)


def day_document(start: pd.Timestamp) -> bytes:
    """Two hourly prices starting at ``start``, both equal to its year."""
    end = start + pd.Timedelta(hours=2)
    return document(
        time_series(
            period(
                start.strftime("%Y-%m-%dT%H:%MZ"),
                end.strftime("%Y-%m-%dT%H:%MZ"),
                "PT60M",
                [(1, start.year), (2, start.year)],
            )
        )
    )


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make retries and throttling instant."""
    monkeypatch.setattr("time.sleep", lambda _seconds: None)


@pytest.fixture(autouse=True)
def api() -> Iterator[responses.RequestsMock]:
    """Intercept every ``requests`` call; an unregistered URL raises, never leaves."""
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        yield mock


def query_of(request: requests.PreparedRequest) -> dict[str, str]:
    """Return a request's query parameters as a dict."""
    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(str(request.url)).query))


def request_kwargs(call: responses.Call) -> dict[str, Any]:
    """Return the keyword arguments ``requests`` passed to the adapter."""
    kwargs: dict[str, Any] = vars(call.request)["req_kwargs"]
    return kwargs


def serve(
    api: responses.RequestsMock, handler: Callable[[dict[str, str]], Outcome]
) -> None:
    """Answer every GET of the API with ``handler(query)``, re-registering."""

    def callback(
        request: requests.PreparedRequest,
    ) -> tuple[int, dict[str, str], bytes]:
        outcome = handler(query_of(request))
        if isinstance(outcome, Exception):
            raise outcome
        status, body = outcome
        return status, {}, body

    api.reset()
    api.add_callback(responses.GET, client_module.DEFAULT_BASE_URL, callback=callback)


@pytest.fixture
def fake_api(api: responses.RequestsMock) -> list[dict[str, str]]:
    """Serve one hourly day per request, keyed on periodStart; record queries."""
    calls: list[dict[str, str]] = []

    def handler(query: dict[str, str]) -> Outcome:
        calls.append(query)
        start = pd.Timestamp(query["periodStart"], tz="UTC")
        if start.year == 2016:
            return 400, ACK_999
        return 200, day_document(start)

    serve(api, handler)
    return calls


def failing(api: responses.RequestsMock, *outcomes: Outcome) -> None:
    """Answer with ``outcomes`` in turn (statuses or exceptions), then succeed."""
    queue = list(outcomes)

    def handler(_query: dict[str, str]) -> Outcome:
        if queue:
            return queue.pop(0)
        return 200, day_document(pd.Timestamp("2020-01-01", tz="UTC"))

    serve(api, handler)


# -- parsing ---------------------------------------------------------------
def test_hourly_prices_parse_to_utc_series() -> None:
    """Hourly points become a UTC-indexed series."""
    xml = document(
        time_series(
            period(
                "2023-01-01T23:00Z",
                "2023-01-02T03:00Z",
                "PT60M",
                [(1, 10), (2, 20), (3, 30), (4, 40)],
            )
        )
    )
    prices = parse_prices(xml)
    assert list(prices) == [10, 20, 30, 40]
    assert prices.index[0] == pd.Timestamp("2023-01-01T23:00Z")
    assert str(pd.DatetimeIndex(prices.index).tz) == "UTC"


def test_a03_curve_fills_omitted_points_forward() -> None:
    """Positions 2 and 3 are omitted because they repeat position 1."""
    xml = document(
        time_series(
            period(
                "2024-05-01T22:00Z", "2024-05-02T02:00Z", "PT60M", [(1, 50), (4, 70)]
            )
        )
    )
    assert list(parse_prices(xml)) == [50, 50, 50, 70]


def test_quarter_hour_resolution() -> None:
    """15-minute periods are parsed on a 15-minute grid."""
    xml = document(
        time_series(
            period(
                "2025-10-01T22:00Z",
                "2025-10-01T23:00Z",
                "PT15M",
                [(1, 1), (2, 2), (3, 3), (4, 4)],
            )
        )
    )
    prices = parse_prices(xml)
    assert len(prices) == 4
    assert prices.index[1] - prices.index[0] == pd.Timedelta(minutes=15)


def test_only_first_classification_sequence_is_kept() -> None:
    """Sequence 2 is dropped when sequence 1 covers the same hours."""
    first = time_series(
        period("2024-01-01T00:00Z", "2024-01-01T02:00Z", "PT60M", [(1, 5), (2, 6)]),
        sequence=1,
    )
    second = time_series(
        period("2024-01-01T00:00Z", "2024-01-01T02:00Z", "PT60M", [(1, 99), (2, 99)]),
        sequence=2,
    )
    assert list(parse_prices(document(second, first))) == [5, 6]


@pytest.mark.parametrize(
    "order", [(1, 0), (0, 1)], ids=["hourly-first", "quarter-first"]
)
def test_mixed_resolutions_take_each_point_from_the_finest_series(
    order: tuple[int, int],
) -> None:
    """A quarter-hour series keeps its own ``:00`` prices next to an hourly one."""
    quarter = time_series(
        period(
            "2025-10-01T00:00Z",
            "2025-10-02T00:00Z",
            "PT15M",
            [(i, i) for i in range(1, 97)],
        )
    )
    hourly = time_series(
        period(
            "2025-10-01T00:00Z",
            "2025-10-02T02:00Z",
            "PT60M",
            [(i, 1000 + i) for i in range(1, 27)],
        )
    )
    pair = (quarter, hourly)
    prices = parse_prices(document(*(pair[i] for i in order)))
    assert list(prices) == [*range(1, 97), 1025, 1026]
    assert prices.index[95] == pd.Timestamp("2025-10-01T23:45Z")
    assert prices.index[96] == pd.Timestamp("2025-10-02T00:00Z")


def test_incomplete_points_are_skipped() -> None:
    """A point without a price is ignored and filled forward."""
    xml = document(
        time_series(
            period("2024-01-01T00:00Z", "2024-01-01T02:00Z", "PT60M", [(1, 5)]).replace(
                "</Period>", "<Point><position>2</position></Point></Period>"
            )
        )
    )
    assert list(parse_prices(xml)) == [5, 5]


def test_period_without_interval_is_an_error() -> None:
    """A period with no time interval cannot be placed on a grid."""
    xml = document(time_series("<Period><resolution>PT60M</resolution></Period>"))
    with pytest.raises(EntsoeError, match="time interval"):
        parse_prices(xml)


def test_document_without_points_means_no_data() -> None:
    """A document with no time series raises NoMatchingDataError."""
    with pytest.raises(NoMatchingDataError):
        parse_prices(document())


def test_acknowledgement_999_means_no_data() -> None:
    """Reason code 999 is the API's "no matching data"."""
    with pytest.raises(NoMatchingDataError):
        parse_prices(ACK_999)


def test_other_acknowledgement_is_an_error() -> None:
    """Any other reason code is reported with its text."""
    with pytest.raises(EntsoeError, match="Bad domain") as info:
        parse_prices(ACK_OTHER)
    assert not isinstance(info.value, NoMatchingDataError)


def test_resolution_parser() -> None:
    """Minutes and hours parse; days do not."""
    assert resolution_to_offset("PT60M") == pd.Timedelta(hours=1)
    assert resolution_to_offset("PT1H") == pd.Timedelta(hours=1)
    with pytest.raises(EntsoeError):
        resolution_to_offset("P1D")


# -- areas and chunks ----------------------------------------------------------
def test_lookup_by_name_and_code() -> None:
    """Areas resolve by name, listed code and unlisted EIC code."""
    assert lookup("PT").code == "10YPT-REN------W"
    assert lookup("10YPT-REN------W").tz == "Europe/Lisbon"
    assert lookup("10Y1001A1001A00X").tz == "UTC"
    with pytest.raises(KeyError):
        lookup("XX")


def test_lookup_ignores_case(fake_api: list[dict[str, str]]) -> None:
    """``de_lu`` is ``DE_LU``, and the tidy ``area`` key is spelt canonically."""
    assert lookup("de_lu") == lookup("DE_LU")
    assert lookup("10yfr-rte------c") == lookup("FR")
    frame = EntsoeClient(FAKE_TOKEN, throttle=0).day_ahead_prices(
        "fr", "2020-01-01", "2020-01-02", tidy=True
    )
    assert set(frame["area"]) == {"FR"}


def test_year_chunks_split_at_utc_new_year() -> None:
    """Ranges are split at each UTC new year."""
    chunks = year_chunks(
        pd.Timestamp("2015-06-01", tz="UTC"), pd.Timestamp("2017-03-01", tz="UTC")
    )
    assert [c[0].strftime("%Y-%m-%d") for c in chunks] == [
        "2015-06-01",
        "2016-01-01",
        "2017-01-01",
    ]
    assert chunks[-1][1] == pd.Timestamp("2017-03-01", tz="UTC")


# -- client with a fake network ----------------------------------------------
def test_missing_token_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a token, a request fails before touching the network."""
    monkeypatch.delenv("ENTSOE_API_TOKEN", raising=False)
    with pytest.raises(EntsoeAuthError):
        EntsoeClient().day_ahead_prices("FR", "2020-01-01", "2020-01-02")


def test_token_from_environment_is_sent(
    monkeypatch: pytest.MonkeyPatch, fake_api: list[dict[str, str]]
) -> None:
    """The environment token is sent as ``securityToken``."""
    monkeypatch.setenv("ENTSOE_API_TOKEN", FAKE_TOKEN)
    EntsoeClient(throttle=0).day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    assert fake_api[0]["securityToken"] == FAKE_TOKEN
    assert fake_api[0]["in_Domain"] == lookup("FR").code


def test_repr_hides_token() -> None:
    """The token never appears in the client's repr."""
    assert FAKE_TOKEN not in repr(EntsoeClient(FAKE_TOKEN))


def test_base_url_must_be_http() -> None:
    """Only http(s) base URLs are accepted."""
    with pytest.raises(ValueError, match="http"):
        EntsoeClient(FAKE_TOKEN, base_url="file:///etc")


def test_end_must_follow_start(fake_api: list[dict[str, str]]) -> None:
    """An empty or reversed range is rejected."""
    with pytest.raises(ValueError, match="after start"):
        EntsoeClient(FAKE_TOKEN).day_ahead_prices("FR", "2020-01-02", "2020-01-01")
    assert not fake_api


def test_multi_year_request_is_chunked_and_skips_empty_years(
    fake_api: list[dict[str, str]],
) -> None:
    """Years are fetched separately and a "no data" year is skipped."""
    client = EntsoeClient(FAKE_TOKEN, throttle=0)
    prices = client.day_ahead_prices("ES", "2015-01-01", "2018-01-01")
    assert [c["periodStart"][:4] for c in fake_api] == ["2015", "2016", "2017"]
    assert sorted(set(prices)) == [2015, 2017]  # 2016 answered "no matching data"


def test_all_empty_range_raises(fake_api: list[dict[str, str]]) -> None:
    """If every chunk is empty, NoMatchingDataError is raised."""
    with pytest.raises(NoMatchingDataError):
        EntsoeClient(FAKE_TOKEN).day_ahead_prices("ES", "2016-02-01", "2016-03-01")


def test_local_time_zone(fake_api: list[dict[str, str]]) -> None:
    """``tz="local"`` converts to the zone's own time; other names pass through."""
    client = EntsoeClient(FAKE_TOKEN)
    local = client.day_ahead_prices("PT", "2020-01-01", "2020-01-02", tz="local")
    assert str(pd.DatetimeIndex(local.index).tz) == "Europe/Lisbon"
    tokyo = client.day_ahead_prices("PT", "2020-01-01", "2020-01-02", tz="Asia/Tokyo")
    assert str(pd.DatetimeIndex(tokyo.index).tz) == "Asia/Tokyo"


def test_cache_avoids_second_request(
    fake_api: list[dict[str, str]], tmp_path: Path
) -> None:
    """A cached chunk is not requested again, and the cache holds no token."""
    client = EntsoeClient(FAKE_TOKEN, cache_dir=tmp_path, throttle=0)
    first = client.day_ahead_prices("PT", "2020-01-01", "2020-01-02")
    second = client.day_ahead_prices("PT", "2020-01-01", "2020-01-02")
    assert len(fake_api) == 1
    pd.testing.assert_series_equal(first, second)
    for path in tmp_path.iterdir():
        assert FAKE_TOKEN not in path.name
        assert FAKE_TOKEN.encode() not in path.read_bytes()


def test_spliced_germany_uses_old_zone_before_split(
    fake_api: list[dict[str, str]],
) -> None:
    """Before the 2018 split the DE-AT-LU zone is queried, after it DE-LU."""
    client = EntsoeClient(FAKE_TOKEN, throttle=0)
    prices = client.day_ahead_prices_spliced("2018-09-01", "2018-11-01")
    domains = [c["in_Domain"] for c in fake_api]
    assert domains == [lookup("DE_AT_LU").code, lookup("DE_LU").code]
    assert fake_api[0]["periodEnd"] == "201809302200"
    assert prices.attrs["area"] == "DE_LU"


def test_errors_do_not_leak_token(api: responses.RequestsMock) -> None:
    """A network error message has the token removed."""

    def callback(
        request: requests.PreparedRequest,
    ) -> tuple[int, dict[str, str], bytes]:
        msg = f"cannot reach {request.url}"
        raise requests.ConnectionError(msg)

    api.add_callback(responses.GET, client_module.DEFAULT_BASE_URL, callback=callback)
    client = EntsoeClient(FAKE_TOKEN, max_retries=0, throttle=0)
    with pytest.raises(EntsoeError) as info:
        client.day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    assert FAKE_TOKEN not in str(info.value)


def test_http_401_is_auth_error(api: responses.RequestsMock) -> None:
    """HTTP 401 means a rejected token, reported without the token."""
    serve(api, lambda _query: (401, b""))
    with pytest.raises(EntsoeAuthError) as info:
        EntsoeClient(FAKE_TOKEN, throttle=0).day_ahead_prices(
            "FR", "2020-01-01", "2020-01-02"
        )
    assert FAKE_TOKEN not in str(info.value)


def test_transient_errors_are_retried(api: responses.RequestsMock) -> None:
    """HTTP 503 and a network error are retried until the request succeeds."""
    failing(api, (503, b""), requests.ConnectionError("reset"))
    prices = EntsoeClient(FAKE_TOKEN, max_retries=2).day_ahead_prices(
        "FR", "2020-01-01", "2020-01-02"
    )
    assert len(prices) == 2


def test_http_error_after_retries(api: responses.RequestsMock) -> None:
    """A persistent 5xx ends in EntsoeHTTPError."""
    failing(api, (500, b""), (500, b""))
    with pytest.raises(EntsoeHTTPError, match="HTTP 500"):
        EntsoeClient(FAKE_TOKEN, max_retries=1).day_ahead_prices(
            "FR", "2020-01-01", "2020-01-02"
        )


@pytest.mark.parametrize(
    "body", [b"not xml", ACK_OTHER], ids=["not-xml", "acknowledgement"]
)
def test_http_400_bodies(api: responses.RequestsMock, body: bytes) -> None:
    """A 400 reports its acknowledgement, or a plain HTTP error if it has none."""
    failing(api, (400, body))
    with pytest.raises(EntsoeError) as info:
        EntsoeClient(FAKE_TOKEN).day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    expected = EntsoeHTTPError if body == b"not xml" else EntsoeError
    assert type(info.value) is expected


def test_retry_loop_without_attempts_reports_failure() -> None:
    """A negative retry count makes no attempt and fails cleanly."""
    client = EntsoeClient(FAKE_TOKEN, max_retries=-1)
    with pytest.raises(EntsoeError, match="after retries"):
        client.day_ahead_prices("FR", "2020-01-01", "2020-01-02")


# -- transport (requests) --------------------------------------------------
def test_default_session_sends_package_user_agent(
    fake_api: list[dict[str, str]], api: responses.RequestsMock
) -> None:
    """The session the client creates sends the package User-Agent."""
    client = EntsoeClient(FAKE_TOKEN, throttle=0)
    assert isinstance(client.session, requests.Session)
    client.day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    sent = api.calls[0].request.headers["User-Agent"]
    assert sent == client_module._USER_AGENT
    assert sent.startswith("entsoe-api")


def test_caller_session_is_used_as_passed(
    fake_api: list[dict[str, str]], api: responses.RequestsMock
) -> None:
    """A caller's session sends the request, and its headers are left alone."""
    session = requests.Session()
    session.headers["User-Agent"] = "my-app/1.0"
    session.headers["X-Trace"] = "abc"
    client = EntsoeClient(FAKE_TOKEN, throttle=0, session=session)
    assert client.session is session
    client.day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    sent = api.calls[0].request.headers
    assert sent["User-Agent"] == "my-app/1.0"
    assert sent["X-Trace"] == "abc"
    assert session.headers["User-Agent"] == "my-app/1.0"
    assert fake_api[0]["securityToken"] == FAKE_TOKEN


def test_timeout_is_passed_to_requests(
    fake_api: list[dict[str, str]], api: responses.RequestsMock
) -> None:
    """The client's timeout reaches every request."""
    EntsoeClient(FAKE_TOKEN, timeout=7.5, throttle=0).day_ahead_prices(
        "FR", "2020-01-01", "2020-01-02"
    )
    assert request_kwargs(api.calls[0])["timeout"] == pytest.approx(7.5)


def test_query_string_matches_the_old_encoding(
    fake_api: list[dict[str, str]], api: responses.RequestsMock
) -> None:
    """The token comes first, then the parameters, urlencoded as before."""
    EntsoeClient(FAKE_TOKEN, throttle=0).day_ahead_prices(
        "FR", "2020-01-01", "2020-01-02"
    )
    query = urllib.parse.urlsplit(str(api.calls[0].request.url)).query
    expected = urllib.parse.urlencode(
        {
            "securityToken": FAKE_TOKEN,
            "documentType": "A44",
            "in_Domain": lookup("FR").code,
            "out_Domain": lookup("FR").code,
            "periodStart": "202001010000",
            "periodEnd": "202001020000",
        }
    )
    assert query == expected


@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectionError("connection reset"),
        requests.Timeout("read timed out"),
        requests.exceptions.ChunkedEncodingError("body cut off"),
    ],
    ids=["connection", "timeout", "chunked"],
)
def test_requests_network_errors_are_retried(
    api: responses.RequestsMock,
    caplog: pytest.LogCaptureFixture,
    error: requests.RequestException,
) -> None:
    """Connection, timeout and truncated-body errors are retried with a WARNING."""
    failing(api, error)
    with caplog.at_level(logging.WARNING, logger="pyentsoe"):
        prices = EntsoeClient(FAKE_TOKEN, max_retries=1).day_ahead_prices(
            "FR", "2020-01-01", "2020-01-02"
        )
    assert len(prices) == 2
    assert len(api.calls) == 2
    assert f"Network error: {error}; retrying in 1.0s (attempt 2 of 2)" in caplog.text


def test_network_error_after_retries_is_redacted(api: responses.RequestsMock) -> None:
    """A network error that outlasts the retries is an EntsoeError without the token."""
    url = f"{client_module.DEFAULT_BASE_URL}?securityToken={FAKE_TOKEN}"
    error = requests.ConnectionError(f"Max retries exceeded with url: {url}")
    failing(api, error, error)
    with pytest.raises(EntsoeError, match="ENTSO-E request failed") as info:
        EntsoeClient(FAKE_TOKEN, max_retries=1).day_ahead_prices(
            "FR", "2020-01-01", "2020-01-02"
        )
    assert FAKE_TOKEN not in str(info.value)
    assert len(api.calls) == 2


def test_other_request_errors_are_not_retried(api: responses.RequestsMock) -> None:
    """Any other requests failure is an EntsoeError at once, token removed."""
    failing(api, requests.TooManyRedirects(f"redirect loop with {FAKE_TOKEN}"))
    with pytest.raises(EntsoeError, match="redirect loop") as info:
        EntsoeClient(FAKE_TOKEN, max_retries=3).day_ahead_prices(
            "FR", "2020-01-01", "2020-01-02"
        )
    assert type(info.value) is EntsoeError
    assert FAKE_TOKEN not in str(info.value)
    assert len(api.calls) == 1


def test_unregistered_request_never_leaves(api: responses.RequestsMock) -> None:
    """With nothing registered, the mock refuses the call instead of the network."""
    with pytest.raises(EntsoeError, match="request failed"):
        EntsoeClient(FAKE_TOKEN, max_retries=0).day_ahead_prices(
            "FR", "2020-01-01", "2020-01-02"
        )


# -- date ranges: an end at year, quarter or month precision is inclusive ---
@pytest.mark.parametrize(
    ("end", "bound"),
    [
        ("2023", "2024-01-01"),
        (" 2023 ", "2024-01-01"),
        ("2023-Q2", "2023-07-01"),
        ("2023Q2", "2023-07-01"),
        ("2023q4", "2024-01-01"),
        ("2023-06", "2023-07-01"),
        ("2024-02", "2024-03-01"),
        ("2023-12", "2024-01-01"),
        ("2023-06-30", "2023-06-30"),
        ("2023-06-30T12:00", "2023-06-30T12:00"),
        (pd.Timestamp("2023-06-30T22:00+00:00"), "2023-06-30T22:00"),
    ],
)
def test_end_bound(end: str | pd.Timestamp, bound: str) -> None:
    """A period end runs to the start of the next period; instants are kept."""
    assert client_module._end_utc(end) == pd.Timestamp(bound, tz="UTC")


@pytest.mark.parametrize("start", ["202406", "2024-06"])
def test_month_start_without_dash(fake_api: list[dict[str, str]], start: str) -> None:
    """``start="202406"`` is the start of June 2024, like ``end="202406"``."""
    EntsoeClient(FAKE_TOKEN, throttle=0).day_ahead_prices("FR", start, "202406")
    assert [(c["periodStart"], c["periodEnd"]) for c in fake_api] == [
        ("202406010000", "202407010000")
    ]


def test_year_start_and_end_cover_the_whole_year(
    fake_api: list[dict[str, str]],
) -> None:
    """``("2023", "2023")`` is all of 2023 rather than an empty range."""
    EntsoeClient(FAKE_TOKEN, throttle=0).day_ahead_prices("FR", "2023", "2023")
    assert [(c["periodStart"], c["periodEnd"]) for c in fake_api] == [
        ("202301010000", "202401010000")
    ]


def test_month_end_covers_the_whole_month(fake_api: list[dict[str, str]]) -> None:
    """A month end includes that month's last day."""
    EntsoeClient(FAKE_TOKEN, throttle=0).day_ahead_prices("FR", "2023-01", "2023-06")
    assert fake_api[0]["periodStart"] == "202301010000"
    assert fake_api[0]["periodEnd"] == "202307010000"


def test_explicit_end_stays_exclusive(fake_api: list[dict[str, str]]) -> None:
    """A full date end is still the exclusive upper instant."""
    EntsoeClient(FAKE_TOKEN, throttle=0).day_ahead_prices(
        "FR", "2023-01-01", "2023-06-30"
    )
    assert fake_api[0]["periodEnd"] == "202306300000"


def test_spliced_year_end_covers_the_whole_year(
    fake_api: list[dict[str, str]],
) -> None:
    """The spliced German series honours a year end too."""
    EntsoeClient(FAKE_TOKEN, throttle=0).day_ahead_prices_spliced("2018", "2018")
    assert [c["in_Domain"] for c in fake_api] == [
        lookup("DE_AT_LU").code,
        lookup("DE_LU").code,
    ]
    assert fake_api[-1]["periodEnd"] == "201901010000"


# -- command line ----------------------------------------------------------
@pytest.fixture
def cli_facade(
    monkeypatch: pytest.MonkeyPatch,
    fake_api: list[dict[str, str]],
    tmp_path: Path,
) -> cli._Cli:
    """A CLI facade whose client talks to the fake API, writing under tmp_path."""
    monkeypatch.setenv("ENTSOE_API_TOKEN", FAKE_TOKEN)
    monkeypatch.chdir(tmp_path)
    return cli._Cli()


def test_cli_areas(cli_facade: cli._Cli) -> None:
    """``areas`` lists every known zone."""
    out = fire.Fire(cli_facade, command=["areas"])
    assert "10YPT-REN------W" in out
    assert len(out.splitlines()) == len(pyentsoe.AREAS)


def test_cli_prices_print_and_write(cli_facade: cli._Cli, tmp_path: Path) -> None:
    """Prices print as text or go to CSV/JSON under ``outputs/``."""
    out = fire.Fire(
        cli_facade, command=["day-ahead-prices", "PT", "2020-01-01", "2020-01-02"]
    )
    assert "2020" in out
    status = fire.Fire(
        cli_facade,
        command=[
            "day-ahead-prices",
            "PT",
            "2020-01-01",
            "2020-01-02",
            "--out",
            "pt.csv",
        ],
    )
    assert status.startswith("Wrote 2 rows")
    assert (tmp_path / "outputs" / "pt.csv").exists()
    fire.Fire(
        cli_facade,
        command=[
            "day-ahead-prices-spliced",
            "2020-01-01",
            "2020-01-02",
            "--out",
            "de.json",
        ],
    )
    saved = json.loads((tmp_path / "outputs" / "de.json").read_text("utf-8"))
    assert list(saved.values()) == [2020, 2020]
    nested = tmp_path / "sub" / "x.csv"
    fire.Fire(
        cli_facade,
        command=[
            "day-ahead-prices",
            "FR",
            "2020-01-01",
            "2020-01-02",
            "--out",
            str(nested),
        ],
    )
    assert nested.exists()


def test_cli_year_range_is_the_whole_year(
    cli_facade: cli._Cli, fake_api: list[dict[str, str]]
) -> None:
    """``day-ahead-prices PT 2023 2023`` fetches all of 2023 (fire passes ints)."""
    out = fire.Fire(cli_facade, command=["day-ahead-prices", "PT", "2023", "2023"])
    assert "2023" in out
    assert fake_api[0]["periodStart"] == "202301010000"
    assert fake_api[0]["periodEnd"] == "202401010000"


def test_main_turns_errors_into_exit_code(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Expected errors print one line and exit with code 1."""

    def boom(*_a: object, **_k: object) -> None:
        msg = "no token"
        raise EntsoeAuthError(msg)

    monkeypatch.setattr(fire, "Fire", boom)
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    assert "Error: no token" in capsys.readouterr().err


def test_module_entry_point(monkeypatch: pytest.MonkeyPatch) -> None:
    """``python -m pyentsoe`` runs the CLI."""
    seen: list[object] = []
    monkeypatch.setattr(fire, "Fire", lambda component, **_k: seen.append(component))
    runpy.run_module("pyentsoe", run_name="__main__")
    assert seen == [cli._Cli]


# -- logging ---------------------------------------------------------------
@pytest.fixture(autouse=True)
def _reset_package_logger() -> Iterator[None]:
    """Undo any CLI logging setup a test made, so tests stay independent."""
    yield
    log = logging.getLogger("pyentsoe")
    for handler in list(log.handlers):
        if getattr(handler, cli._CLI_HANDLER_FLAG, False):
            log.removeHandler(handler)
            handler.close()
    log.setLevel(logging.NOTSET)


def test_request_logs_without_the_token(
    fake_api: list[dict[str, str]], caplog: pytest.LogCaptureFixture
) -> None:
    """Request, status and chunk lines are logged, and the token never is."""
    canary = "11111111-canary-0000-000000000000"
    client = EntsoeClient(canary, throttle=0.5)
    with caplog.at_level(logging.DEBUG, logger="pyentsoe"):
        client.day_ahead_prices("ES", "2015-01-01", "2017-01-01")
    assert "GET https://web-api.tp.entsoe.eu/api documentType=A44" in caplog.text
    assert "HTTP 200 in" in caplog.text
    assert "HTTP 400 in" in caplog.text
    assert "ES: chunk 1 of 2 (2015-01-01 to 2016-01-01), 2 prices" in caplog.text
    assert "ES: chunk 2 of 2 (2016-01-01 to 2017-01-01), no data" in caplog.text
    assert "Throttling: sleeping" in caplog.text
    assert "Fetched 2 day-ahead prices for ES in 2 chunk(s)" in caplog.text
    assert canary not in caplog.text


def test_cache_hit_is_logged(
    fake_api: list[dict[str, str]], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A chunk served from the disk cache says so at DEBUG."""
    client = EntsoeClient(FAKE_TOKEN, cache_dir=tmp_path, throttle=0)
    client.day_ahead_prices("PT", "2020-01-01", "2020-01-02")
    with caplog.at_level(logging.DEBUG, logger="pyentsoe"):
        client.day_ahead_prices("PT", "2020-01-01", "2020-01-02")
    assert "Cache hit: A44_" in caplog.text


@pytest.mark.parametrize("days_to_end", [1, -3], ids=["ends-ahead", "ended-lately"])
def test_recent_chunk_is_fetched_again(
    api: responses.RequestsMock, tmp_path: Path, days_to_end: int
) -> None:
    """A chunk that has not settled is never cached, so new hours arrive."""
    calls: list[dict[str, str]] = []

    def handler(query: dict[str, str]) -> Outcome:
        calls.append(query)
        start = pd.Timestamp(query["periodStart"], tz="UTC")
        hours = len(calls)  # the API has one more hour on every request
        end = start + pd.Timedelta(hours=hours)
        points = [(p, 50.0) for p in range(1, hours + 1)]
        lo, hi = (t.strftime("%Y-%m-%dT%H:%MZ") for t in (start, end))
        return 200, document(time_series(period(lo, hi, "PT60M", points)))

    serve(api, handler)
    today = pd.Timestamp.now(tz="UTC").floor("D")
    start, end = today - pd.Timedelta(days=5), today + pd.Timedelta(days=days_to_end)
    client = EntsoeClient(FAKE_TOKEN, cache_dir=tmp_path, throttle=0)
    first = client.day_ahead_prices("PT", start, end)
    chunks = len(calls)  # one, or two when the range spans a new year
    second = client.day_ahead_prices("PT", start, end)
    assert len(calls) == 2 * chunks
    assert len(second) > len(first)
    assert list(tmp_path.iterdir()) == []


def test_cache_entry_from_before_the_chunk_settled_is_refetched(
    fake_api: list[dict[str, str]], tmp_path: Path
) -> None:
    """An entry written before its chunk ended is replaced, then served."""
    client = EntsoeClient(FAKE_TOKEN, cache_dir=tmp_path, throttle=0)
    client.day_ahead_prices("PT", "2020-01-01", "2020-01-02")
    (entry,) = tmp_path.iterdir()
    written = pd.Timestamp("2020-01-01T12:00Z").timestamp()  # mid-chunk
    os.utime(entry, (written, written))
    client.day_ahead_prices("PT", "2020-01-01", "2020-01-02")
    assert len(fake_api) == 2
    assert entry.stat().st_mtime > written
    client.day_ahead_prices("PT", "2020-01-01", "2020-01-02")
    assert len(fake_api) == 2


def test_retries_are_logged_without_the_token(
    api: responses.RequestsMock, caplog: pytest.LogCaptureFixture
) -> None:
    """Each retry is a WARNING naming the reason; a URL in it is redacted."""
    canary = "22222222-canary-0000-000000000000"
    url = f"https://example.invalid/?securityToken={canary}"
    failing(api, (503, b""), requests.ConnectionError(f"reset at {url}"))
    with caplog.at_level(logging.WARNING, logger="pyentsoe"):
        EntsoeClient(canary, max_retries=2).day_ahead_prices(
            "FR", "2020-01-01", "2020-01-02"
        )
    assert "HTTP 503; retrying in 1.0s (attempt 2 of 3)" in caplog.text
    assert "Network error: reset at" in caplog.text
    assert canary not in caplog.text


@pytest.mark.parametrize(
    "logger_name",
    [
        "urllib3.connectionpool",
        "urllib3.util.retry",
        # urllib3 2.x logs the full URL here at WARNING when a response's
        # headers fail to parse, and at INFO when a PoolManager redirects.
        "urllib3.connection",
        "urllib3.poolmanager",
        "pyentsoe",
    ],
)
def test_logged_urls_are_redacted(
    logger_name: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A URL with the token in the query comes out masked."""
    canary = "33333333-canary-0000-000000000000"
    EntsoeClient(canary)
    with caplog.at_level(logging.DEBUG, logger=logger_name):
        logging.getLogger(logger_name).info(
            "GET https://web-api.tp.entsoe.eu/api?securityToken=%s", canary
        )
    assert canary not in caplog.text
    assert "securityToken=***" in caplog.text


def test_urllib3_debug_request_line_is_masked(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """urllib3's own DEBUG request line, with the token in the URL, is masked."""
    canary = "55555555-canary-0000-000000000000"
    EntsoeClient(canary)
    with caplog.at_level(logging.DEBUG, logger="urllib3.connectionpool"):
        # The exact call urllib3's connection pool makes for every request.
        logging.getLogger("urllib3.connectionpool").debug(
            '%s://%s:%s "%s %s %s" %s %s',
            "https",
            "web-api.tp.entsoe.eu",
            443,
            "GET",
            f"/api?securityToken={canary}&documentType=A44",
            "HTTP/1.1",
            200,
            None,
        )
    assert canary not in caplog.text
    assert '"GET /api?securityToken=***&documentType=A44 HTTP/1.1" 200' in caplog.text


def test_redaction_masks_registered_token_outside_urls(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A registered token is masked even when it is not in a query string."""
    canary = "44444444-canary-0000-000000000000"
    EntsoeClient(canary)
    with caplog.at_level(logging.DEBUG, logger="pyentsoe"):
        logging.getLogger("pyentsoe").debug("oops, token was %s", canary)
    assert canary not in caplog.text
    assert "oops, token was ***" in caplog.text


def test_short_tokens_are_not_registered() -> None:
    """A tiny token is not masked as plain text, which would mangle other words."""
    EntsoeClient("k")
    assert "k" not in client_module._REDACT_FILTER.secrets


def test_cli_write_is_logged(
    cli_facade: cli._Cli, caplog: pytest.LogCaptureFixture
) -> None:
    """Writing an extract is reported at INFO."""
    with caplog.at_level(logging.INFO, logger="pyentsoe"):
        fire.Fire(
            cli_facade,
            command=[
                "day-ahead-prices",
                "PT",
                "2020-01-01",
                "2020-01-02",
                "--out",
                "pt.csv",
            ],
        )
    assert f"Wrote 2 rows to {Path('outputs') / 'pt.csv'}" in caplog.text


def test_configure_logging_rejects_unknown_level() -> None:
    """A misspelled level is a clear error, not a silent default."""
    with pytest.raises(ValueError, match="log_level must be one of"):
        cli._configure_logging("loud")


def test_configure_logging_does_not_stack_handlers() -> None:
    """Reconfiguring replaces the CLI handlers instead of adding more."""
    cli._configure_logging("INFO")
    cli._configure_logging("DEBUG")
    log = logging.getLogger("pyentsoe")
    ours = [h for h in log.handlers if getattr(h, cli._CLI_HANDLER_FLAG, False)]
    assert len(ours) == 1
    assert log.level == logging.DEBUG


def test_configure_logging_console_goes_to_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Console log lines go to stderr so stdout stays pipeable."""
    cli._configure_logging("INFO")
    logging.getLogger("pyentsoe").info("hello from the log")
    captured = capsys.readouterr()
    assert "hello from the log" in captured.err
    assert "hello from the log" not in captured.out


def test_configure_logging_file_gets_debug(tmp_path: Path) -> None:
    """The log file records DEBUG lines even when the console is quieter."""
    log_file = tmp_path / "run.log"
    cli._configure_logging("WARNING", str(log_file))
    logging.getLogger("pyentsoe").debug("detail for the file")
    text = log_file.read_text(encoding="utf-8")
    assert "pyentsoe - DEBUG - detail for the file" in text


@pytest.mark.parametrize(
    "command",
    [
        ["--log-level", "info", "areas"],
        ["areas", "--log-level", "info"],
    ],
)
def test_cli_log_level_flag(
    command: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """--log-level works before or after the subcommand."""
    out = fire.Fire(cli._Cli, command=command)
    assert "10YPT-REN------W" in out
    assert logging.getLogger("pyentsoe").level == logging.INFO
    assert "INFO" not in capsys.readouterr().out


def test_cli_bare_log_file_goes_to_outputs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A bare --log-file name is written into ``outputs/``."""
    monkeypatch.chdir(tmp_path)
    fire.Fire(cli._Cli, command=["areas", "--log-file", "run.log"])
    logging.getLogger("pyentsoe").debug("into the file")
    assert "into the file" in (tmp_path / "outputs" / "run.log").read_text("utf-8")


def _raise_kaboom() -> None:
    """Raise an error, so a test can log a real traceback."""
    msg = "kaboom"
    raise RuntimeError(msg)


def test_log_file_traceback_has_no_color(tmp_path: Path) -> None:
    """A traceback colored on the console is written plain to the log file."""
    log_file = tmp_path / "run.log"
    cli._configure_logging("DEBUG", str(log_file))
    log = logging.getLogger("pyentsoe")
    for handler in log.handlers:
        if isinstance(handler.formatter, colorlog.ColoredFormatter):
            handler.formatter.force_color = True
    try:
        _raise_kaboom()
    except RuntimeError as exc:
        log.debug("Command failed", exc_info=exc)
    text = log_file.read_text(encoding="utf-8")
    assert "RuntimeError: kaboom" in text
    assert "\x1b[" not in text


def test_main_writes_traceback_to_log_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """On an expected error the log file keeps the full traceback."""
    log_file = tmp_path / "entsoe.log"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pyentsoe",
            "--log-file",
            str(log_file),
            "day-ahead-prices",
            "FR",
            "2020-01-01",
            "2020-01-02",
        ],
    )
    monkeypatch.delenv("ENTSOE_API_TOKEN", raising=False)
    with pytest.raises(SystemExit):
        cli.main()
    text = log_file.read_text(encoding="utf-8")
    assert "Command failed" in text
    assert "Traceback" in text


# -- metadata --------------------------------------------------------------
def test_version_matches_citation_and_package() -> None:
    """pyproject.toml, CITATION.cff, the README and ``__version__`` agree."""
    pyproject = (ROOT / "pyproject.toml").read_text("utf-8")
    version = pyproject.split('\nversion = "', 1)[1].split('"', 1)[0]
    citation = (ROOT / "CITATION.cff").read_text("utf-8")
    readme = (ROOT / "README.md").read_text("utf-8")
    assert f'version: "{version}"' in citation
    assert f"(version {version})" in readme
    assert pyentsoe.__version__ == version


# -- tidy, polars, parquet and incremental updates ------------------------
@pytest.fixture
def price_api(api: responses.RequestsMock) -> list[float]:
    """Serve hourly prices from 2020-01-01T00:00Z taken from a mutable list."""
    values: list[float] = [10.0, 20.0, 30.0]

    def handler(_query: dict[str, str]) -> Outcome:
        start = pd.Timestamp("2020-01-01T00:00Z")
        end = start + pd.Timedelta(hours=len(values))
        points = list(enumerate(values, start=1))
        xml = document(
            time_series(
                period(
                    start.strftime("%Y-%m-%dT%H:%MZ"),
                    end.strftime("%Y-%m-%dT%H:%MZ"),
                    "PT60M",
                    points,
                )
            )
        )
        return 200, xml

    serve(api, handler)
    return values


@pytest.fixture
def entsoe(monkeypatch: pytest.MonkeyPatch) -> EntsoeClient:
    """A client with a dummy token and no cache."""
    monkeypatch.setenv("ENTSOE_API_TOKEN", FAKE_TOKEN)
    return EntsoeClient()


def test_default_output_is_unchanged(
    price_api: list[float], entsoe: EntsoeClient
) -> None:
    """Without the switches the method still returns the price series."""
    prices = entsoe.day_ahead_prices("PT", "2020-01-01", "2020-01-02")
    assert isinstance(prices, pd.Series)
    assert prices.name == "price"
    assert list(prices) == [10.0, 20.0, 30.0]


def test_tidy_columns_dtypes_and_utc_dates(
    price_api: list[float], entsoe: EntsoeClient
) -> None:
    """tidy=True gives date (UTC, naive), area, value, unit; tz is ignored."""
    frame = entsoe.day_ahead_prices(
        "PT", "2020-01-01", "2020-01-02", tz="local", tidy=True
    )
    assert list(frame.columns) == ["date", "area", "value", "unit"]
    assert frame["date"].dtype == "datetime64[ns]"
    assert frame["area"].dtype == "string"
    assert frame["value"].dtype == "float64"
    assert isinstance(frame["unit"].dtype, pd.StringDtype)
    assert frame["date"].iloc[0] == pd.Timestamp("2020-01-01 00:00")
    assert set(frame["area"]) == {"PT"}
    assert set(frame["unit"]) == {"EUR/MWh"}
    assert list(frame.index) == [0, 1, 2]


def test_tidy_coerces_non_numeric_and_sorts() -> None:
    """Non-numeric values become NaN; rows sort by the dimensions, then date."""
    frame = pd.DataFrame(
        {
            "date": ["2020-01-02", "2020-01-01", "2020-01-01"],
            "area": ["PT", "PT", "FR"],
            "value": ["1.5", "n/a", 3],
            "unit": [None, "EUR/MWh", "EUR/MWh"],
        }
    )
    tidy = finish_tidy(frame, ["area"])
    assert list(tidy["area"]) == ["FR", "PT", "PT"]
    assert list(tidy["date"].dt.day) == [1, 1, 2]
    assert pd.isna(tidy["value"].iloc[1])
    assert tidy["unit"].iloc[2] is pd.NA


def test_spliced_tidy_reports_one_area(
    fake_api: list[dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The spliced German series is a single ``DE_LU`` area in the tidy shape."""
    monkeypatch.setenv("ENTSOE_API_TOKEN", FAKE_TOKEN)
    frame = EntsoeClient().day_ahead_prices_spliced(
        "2018-09-30", "2018-10-02", tidy=True
    )
    assert set(frame["area"]) == {"DE_LU"}
    assert frame["date"].is_monotonic_increasing


def test_as_polars(price_api: list[float], entsoe: EntsoeClient) -> None:
    """as_polars returns polars frames in both shapes."""
    pl = pytest.importorskip("polars")
    default = entsoe.day_ahead_prices("PT", "2020-01-01", "2020-01-02", as_polars=True)
    assert isinstance(default, pl.DataFrame)
    assert default.columns == ["time", "price"]
    tidy = entsoe.day_ahead_prices_spliced(
        "2020-01-01", "2020-01-02", tidy=True, as_polars=True
    )
    assert tidy.columns == ["date", "area", "value", "unit"]


def test_as_polars_without_polars(
    price_api: list[float], entsoe: EntsoeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing polars install raises an ImportError naming the extra."""
    monkeypatch.setitem(sys.modules, "polars", None)
    with pytest.raises(ImportError, match=r'pip install "entsoe-api\[polars\]"'):
        entsoe.day_ahead_prices("PT", "2020-01-01", "2020-01-02", as_polars=True)


@pytest.mark.parametrize("tidy", [False, True])
def test_to_parquet_round_trip(
    price_api: list[float], entsoe: EntsoeClient, tmp_path: Path, *, tidy: bool
) -> None:
    """The Parquet file reads back equal to the fetched frame."""
    path = entsoe.to_parquet(
        tmp_path / "p.parquet", "PT", "2020-01-01", "2020-01-02", tidy=tidy
    )
    expected = entsoe._frame("PT", "2020-01-01", "2020-01-02", tidy=tidy)
    pd.testing.assert_frame_equal(pd.read_parquet(path), expected)


def test_to_parquet_spliced(fake_api: list[dict[str, str]], tmp_path: Path) -> None:
    """``DE_SPLICED`` selects the spliced German series, honouring ``tz``."""
    client = EntsoeClient(token=FAKE_TOKEN)
    path = client.to_parquet(
        tmp_path / "de.parquet", "DE_SPLICED", "2020-01-01", "2020-01-02", tz="local"
    )
    back = pd.read_parquet(path)
    assert str(back["time"].dt.tz) == "Europe/Berlin"


@pytest.mark.parametrize("tidy", [False, True])
def test_update_csv_cycle(
    price_api: list[float],
    entsoe: EntsoeClient,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    *,
    tidy: bool,
) -> None:
    """First run, idempotent rerun, then a revision plus a new hour."""
    caplog.set_level(logging.INFO, logger="pyentsoe")
    path = tmp_path / "pt.csv"
    args = ("PT", "2020-01-01", "2020-01-02")
    first = entsoe.update_csv(path, *args, tidy=tidy)
    assert len(first) == 3
    assert f"Created {path} with 3 rows" in caplog.text

    before = path.read_bytes()
    assert entsoe.update_csv(path, *args, tidy=tidy).empty
    assert path.read_bytes() == before
    assert "is already up to date" in caplog.text

    price_api[1] = 25.0  # a revision
    price_api.append(40.0)  # a new hour
    changed = entsoe.update_csv(path, *args, tidy=tidy)
    value = "value" if tidy else "price"
    assert list(changed[value]) == [25.0, 40.0]
    assert "Upserted 2 new/revised rows" in caplog.text
    stored = pd.read_csv(path)
    assert list(stored[value]) == [10.0, 25.0, 30.0, 40.0]

    # History outside a later, shorter pull is kept.
    del price_api[2:]
    assert entsoe.update_csv(path, *args, tidy=tidy).empty
    assert len(pd.read_csv(path)) == 4


@pytest.mark.parametrize("blank", [b"", b"\r\n"])
def test_update_csv_blank_file_is_no_prior(
    price_api: list[float], entsoe: EntsoeClient, tmp_path: Path, blank: bytes
) -> None:
    """A zero-byte or blank stored CSV counts as no existing data."""
    path = tmp_path / "pt.csv"
    path.write_bytes(blank)
    args = ("PT", "2020-01-01", "2020-01-02")
    assert len(entsoe.new_observations(path, *args)) == 3
    assert len(entsoe.update_csv(path, *args)) == 3
    assert list(pd.read_csv(path)["price"]) == [10.0, 20.0, 30.0]


def test_new_observations(
    price_api: list[float], entsoe: EntsoeClient, tmp_path: Path
) -> None:
    """Only missing (and optionally revised) rows come back."""
    args = ("PT", "2020-01-01", "2020-01-02")
    existing = entsoe._frame(*args)
    assert entsoe.new_observations(tmp_path / "missing.csv", *args).shape[0] == 3
    price_api[0] = 11.0
    price_api.append(40.0)
    new = entsoe.new_observations(existing, *args)
    assert list(new["price"]) == [11.0, 40.0]
    only_new = entsoe.new_observations(existing, *args, include_revisions=False)
    assert list(only_new["price"]) == [40.0]


def test_new_observations_tidy_csv_round_trip(
    price_api: list[float], entsoe: EntsoeClient, tmp_path: Path
) -> None:
    """A tidy CSV (string dates, string area) matches a fresh tidy pull."""
    path = tmp_path / "tidy.csv"
    args = ("PT", "2020-01-01", "2020-01-02")
    entsoe.update_csv(path, *args, tidy=True)
    assert entsoe.new_observations(path, *args, tidy=True).empty
    with pytest.raises(ValueError, match="other shape"):
        entsoe.new_observations(path, *args)


def test_update_csv_matches_offsets_in_local_time(
    price_api: list[float], entsoe: EntsoeClient, tmp_path: Path
) -> None:
    """Local-time CSV stamps (with offsets) round-trip to the same keys."""
    path = tmp_path / "local.csv"
    args = ("PT", "2020-01-01", "2020-01-02")
    entsoe.update_csv(path, *args, tz="Europe/Berlin")
    assert "+01:00" in path.read_text("utf-8")
    price_api.append(40.0)
    changed = entsoe.update_csv(path, *args, tz="Europe/Berlin")
    assert list(changed["price"]) == [40.0]
    assert len(pd.read_csv(path)) == 4


def test_cli_tidy_parquet_and_update(cli_facade: cli._Cli, tmp_path: Path) -> None:
    """--tidy, .parquet output, to-parquet and update-csv work through fire."""
    base = ["PT", "2020-01-01", "2020-01-02"]
    out = fire.Fire(cli_facade, command=["day-ahead-prices", *base, "--tidy"])
    assert "EUR/MWh" in out
    assert "date" in out.splitlines()[0]
    fire.Fire(cli_facade, command=["day-ahead-prices", *base, "--out", "a.parquet"])
    assert list(pd.read_parquet(tmp_path / "outputs" / "a.parquet").columns) == [
        "time",
        "price",
    ]
    fire.Fire(
        cli_facade,
        command=["day-ahead-prices", *base, "--tidy", "--out", "t.json"],
    )
    records = json.loads((tmp_path / "outputs" / "t.json").read_text("utf-8"))
    assert records[0]["area"] == "PT"
    fire.Fire(
        cli_facade,
        command=["day-ahead-prices-spliced", "2020-01-01", "2020-01-02", "--tidy"],
    )
    status = fire.Fire(cli_facade, command=["to-parquet", "b.parquet", *base, "--tidy"])
    assert status == f"Wrote {Path('outputs') / 'b.parquet'}"
    assert "unit" in pd.read_parquet(tmp_path / "outputs" / "b.parquet").columns
    first = fire.Fire(cli_facade, command=["update-csv", "u.csv", *base, "--tidy"])
    assert first.startswith("Wrote 2 new/revised rows")
    again = fire.Fire(cli_facade, command=["update-csv", "u.csv", *base, "--tidy"])
    assert again.startswith("Wrote 0 new/revised rows")
    fire.Fire(
        cli_facade, command=["day-ahead-prices", *base, "--tidy", "--out", "c.csv"]
    )
    assert pd.read_csv(tmp_path / "outputs" / "c.csv").columns[0] == "date"


# -- request limit -----------------------------------------------------------
def count_waits(client: EntsoeClient, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count the throttle waits of ``client``, one list item per wait."""
    waits: list[int] = []
    original = client._limiter.wait

    def wait() -> None:
        waits.append(1)
        original()

    monkeypatch.setattr(client._limiter, "wait", wait)
    return waits


def test_rate_limit_is_the_published_one() -> None:
    """The limit is 400 a minute per token, with its source and read date."""
    limit = pyentsoe.RATE_LIMIT
    assert limit.per_minute == 400
    assert limit.interval == pytest.approx(0.15)
    assert "12783148966036" in limit.source
    assert "2026-12-05" in limit.source


def test_default_throttle_is_slower_than_the_limit() -> None:
    """The default keeps 0.2 s between requests, below the limit's 0.15 s."""
    assert EntsoeClient(FAKE_TOKEN).throttle == pytest.approx(0.2)


@pytest.mark.parametrize("throttle", [None, 0], ids=["none", "zero"])
def test_throttle_cannot_be_disabled(throttle: float | None) -> None:
    """``None`` or ``0`` means the limit's own spacing, not no throttle."""
    assert EntsoeClient(FAKE_TOKEN, throttle=throttle).throttle == pytest.approx(0.15)


def test_slower_throttle_is_kept() -> None:
    """A longer pause than the limit's is allowed."""
    assert EntsoeClient(FAKE_TOKEN, throttle=1.5).throttle == pytest.approx(1.5)


def test_faster_throttle_raises() -> None:
    """Asking for more than 400 requests a minute is refused at construction."""
    with pytest.raises(RateLimitError, match="400"):
        EntsoeClient(FAKE_TOKEN, throttle=0.1)


def test_clients_share_one_budget() -> None:
    """Clients of the same API host draw on one request history."""
    one, two = EntsoeClient(FAKE_TOKEN), EntsoeClient(FAKE_TOKEN, throttle=None)
    other = EntsoeClient(FAKE_TOKEN, base_url="https://example.test/api")
    assert one._limiter._state is two._limiter._state
    assert one._limiter._state is not other._limiter._state


def test_every_attempt_waits_on_the_throttle(
    api: responses.RequestsMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retries wait on the throttle too, not only successful requests."""
    failing(api, (503, b""), requests.ConnectionError("reset"))
    client = EntsoeClient(FAKE_TOKEN, max_retries=2)
    waits = count_waits(client, monkeypatch)
    client.day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    assert len(waits) == 3


def test_every_chunk_waits_and_cache_hits_do_not(
    fake_api: list[dict[str, str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each yearly chunk waits on the throttle; a cached chunk does not."""
    client = EntsoeClient(FAKE_TOKEN, cache_dir=tmp_path)
    waits = count_waits(client, monkeypatch)
    client.day_ahead_prices("PT", "2018-01-01", "2020-01-01")
    assert len(waits) == len(fake_api) == 2
    client.day_ahead_prices("PT", "2018-01-01", "2020-01-01")
    assert len(waits) == 2


def test_http_429_is_not_retried(api: responses.RequestsMock) -> None:
    """A 429 means a ban of about 10 minutes: raise at once, no retry."""
    calls: list[dict[str, str]] = []

    def handler(query: dict[str, str]) -> Outcome:
        calls.append(query)
        return 429, b""

    serve(api, handler)
    with pytest.raises(EntsoeRateLimitError, match="10 minutes") as info:
        EntsoeClient(FAKE_TOKEN, max_retries=3).day_ahead_prices(
            "FR", "2020-01-01", "2020-01-02"
        )
    assert len(calls) == 1
    assert isinstance(info.value, EntsoeHTTPError)
    assert FAKE_TOKEN not in str(info.value)


def answer_503(api: responses.RequestsMock, retry_after: str) -> list[int]:
    """Answer one 503 with ``Retry-After``, then a document; count the calls."""
    calls: list[int] = []

    def callback(
        _request: requests.PreparedRequest,
    ) -> tuple[int, dict[str, str], bytes]:
        calls.append(1)
        if len(calls) == 1:
            return 503, {"Retry-After": retry_after}, b""
        return 200, {}, day_document(pd.Timestamp("2020-01-01", tz="UTC"))

    api.add_callback(responses.GET, client_module.DEFAULT_BASE_URL, callback=callback)
    return calls


def test_retry_after_is_honoured_in_full(
    api: responses.RequestsMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 503 with ``Retry-After: 45`` waits 45 s, not the shorter backoff."""
    sleeps: list[float] = []
    monkeypatch.setattr("time.sleep", sleeps.append)
    calls = answer_503(api, "45")
    EntsoeClient(FAKE_TOKEN, max_retries=2).day_ahead_prices(
        "FR", "2020-01-01", "2020-01-02"
    )
    assert len(calls) == 2
    assert 45.0 in sleeps


def test_long_retry_after_is_not_cut_short(api: responses.RequestsMock) -> None:
    """A ``Retry-After`` longer than 120 s ends the retries instead."""
    calls = answer_503(api, "600")
    with pytest.raises(EntsoeHTTPError, match="HTTP 503"):
        EntsoeClient(FAKE_TOKEN, max_retries=2).day_ahead_prices(
            "FR", "2020-01-01", "2020-01-02"
        )
    assert len(calls) == 1
