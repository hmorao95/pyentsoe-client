"""This module tests :mod:`pyentsoe.client`; the network is faked throughout."""

from __future__ import annotations  # For postponed evaluation of annotations

import datetime as dt  # For dates given as objects
import logging  # For the captured log levels
import re  # For matching the answer log lines
import ssl  # For a certificate failure
import traceback  # For what an uncaught error would print
import urllib.parse  # For reading and encoding query strings
from typing import (
    TYPE_CHECKING,  # For imports needed only by the type checker
    Any,  # For dates of several types
)

import numpy as np  # For NumPy numbers and dates
import pandas as pd  # For the chunk bounds and timestamps
import pytest  # For fixtures, log capture and raises checks
import requests  # For transport errors and request types
import responses  # For the HTTP mock
from wrapkit.testing import FakeSession  # For a caller's own session

import pyentsoe  # For the package's re-exported rate limit
from fakes import (
    ACK_OTHER,  # For an error acknowledgement
    FAKE_TOKEN,  # For the dummy token
    REFUSALS,  # For the refusals that carry the code of an empty answer
    acknowledgement,  # For the API's error document
    day_document,  # For a one-day price document
    failing,  # For answers that fail, then succeed
    request_kwargs,  # For the arguments passed to the adapter
    serve,  # For answering the API's GETs
)
from pyentsoe import (
    EntsoeAuthError,  # For token errors
    EntsoeClient,  # For the client under test
    EntsoeError,  # For the base error expected
    EntsoeHTTPError,  # For HTTP errors expected
    EntsoeRateLimitError,  # For the HTTP 429 error
    NoMatchingDataError,  # For the no-data error
    RateLimitError,  # For the too-fast throttle error
    lookup,  # For the zones' EIC codes
)
from pyentsoe import client as client_module  # For the base URL and User-Agent
from pyentsoe.client import year_chunks  # For the chunk splitter under test

if TYPE_CHECKING:
    from pathlib import Path  # For the temporary folder's type

    from fakes import (
        Outcome,  # For the handler's return type
    )


def test_year_chunks_split_at_utc_new_year() -> None:
    """This function checks that ranges are split at each UTC new year."""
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
    """This function checks that without a token, a request fails before touching the network, with a hint."""
    monkeypatch.delenv("ENTSOE_API_TOKEN", raising=False)
    message = (
        "No ENTSO-E token. Pass token=... or set the ENTSOE_API_TOKEN environment "
        "variable (ask transparency@entsoe.eu for Restful API access)."
    )
    with pytest.raises(EntsoeAuthError, match=f"^{re.escape(message)}$"):
        EntsoeClient().day_ahead_prices("FR", "2020-01-01", "2020-01-02")


def test_token_from_environment_is_sent(
    monkeypatch: pytest.MonkeyPatch, fake_api: list[dict[str, str]]
) -> None:
    """This function checks that the environment token is sent as ``securityToken``."""
    monkeypatch.setenv("ENTSOE_API_TOKEN", FAKE_TOKEN)
    EntsoeClient(throttle=0).day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    assert fake_api[0]["securityToken"] == FAKE_TOKEN
    assert fake_api[0]["in_Domain"] == lookup("FR").code


def test_repr_hides_token() -> None:
    """This function checks that the token never appears in the client's repr."""
    assert FAKE_TOKEN not in repr(EntsoeClient(FAKE_TOKEN))


def test_base_url_must_be_http() -> None:
    """This function checks that only http(s) base URLs are accepted."""
    with pytest.raises(ValueError, match="http"):
        EntsoeClient(FAKE_TOKEN, base_url="file:///etc")


def test_end_must_follow_start(fake_api: list[dict[str, str]]) -> None:
    """This function checks that an empty or reversed range is rejected."""
    with pytest.raises(ValueError, match="after start"):
        EntsoeClient(FAKE_TOKEN).day_ahead_prices("FR", "2020-01-02", "2020-01-01")
    assert not fake_api


def test_multi_year_request_is_chunked_and_skips_empty_years(
    fake_api: list[dict[str, str]],
) -> None:
    """This function checks that years are fetched separately and a "no data" year is skipped."""
    client = EntsoeClient(FAKE_TOKEN, throttle=0)
    prices = client.day_ahead_prices("ES", "2015-01-01", "2018-01-01")
    assert [c["periodStart"][:4] for c in fake_api] == ["2015", "2016", "2017"]
    assert sorted(set(prices)) == [2015, 2017]  # 2016 answered "no matching data"


def test_all_empty_range_raises(fake_api: list[dict[str, str]]) -> None:
    """This function checks that NoMatchingDataError is raised if every chunk is empty."""
    with pytest.raises(NoMatchingDataError):
        EntsoeClient(FAKE_TOKEN).day_ahead_prices("ES", "2016-02-01", "2016-03-01")


@pytest.mark.parametrize("status", [200, 400])
@pytest.mark.parametrize("text", REFUSALS.values(), ids=REFUSALS)
def test_refused_year_stops_the_download(
    api: responses.RequestsMock,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    text: str,
    status: int,
) -> None:
    """This function checks that a refusal in the middle of a long range is raised, and no file is written or changed."""

    def handler(query: dict[str, str]) -> Outcome:
        start = pd.Timestamp(query["periodStart"], tz="UTC")
        if start.year == 2023:
            return status, acknowledgement(text)
        return 200, day_document(start)

    serve(api, handler)
    client = EntsoeClient(FAKE_TOKEN)
    path = tmp_path / "pt.csv"
    client.update_csv(path, "PT", "2022", "2022")
    before = path.read_bytes()
    with pytest.raises(EntsoeError, match=re.escape(text.strip())) as info:
        client.update_csv(path, "PT", "2022", "2024")
    assert not isinstance(info.value, NoMatchingDataError)
    assert path.read_bytes() == before
    with pytest.raises(EntsoeError, match=re.escape(text.strip())):
        client.to_parquet(tmp_path / "pt.parquet", "PT", "2022", "2024")
    assert not (tmp_path / "pt.parquet").exists()
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    message = "PT: chunk 2 of 3 (2023-01-01 to 2024-01-01) failed; the years fetched before it are not kept"
    assert warned == [message, message]


def test_snapshot_replays_without_a_token(
    api: responses.RequestsMock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """This function checks that a snapshot recorded with a token needs none to be read, and does not hold it."""
    token = "made up+token/0123456789=="  # ruff: ignore[hardcoded-password-string] - made up
    args = ("PT", "2020-01-01", "2020-01-02")
    serve(api, lambda _query: (200, day_document(pd.Timestamp(args[1], tz="UTC"))))
    folder = tmp_path / "snapshot"
    monkeypatch.setenv("WRAPKIT_SNAPSHOT_DIR", str(folder))
    monkeypatch.setenv("WRAPKIT_SNAPSHOT", "record")
    recorded = EntsoeClient(token).day_ahead_prices(*args)
    assert len(api.calls) == 1

    monkeypatch.setenv("WRAPKIT_SNAPSHOT", "replay")
    monkeypatch.delenv("ENTSOE_API_TOKEN", raising=False)
    assert EntsoeClient().day_ahead_prices(*args).equals(recorded)
    assert EntsoeClient(token).day_ahead_prices(*args).equals(recorded)
    assert len(api.calls) == 1
    files = [path for path in folder.rglob("*") if path.is_file()]
    assert files
    for path in files:
        stored = path.name.encode() + path.read_bytes()
        for form in (token, token[:12], token[-12:]):
            assert form.encode() not in stored
            assert urllib.parse.quote(form, safe="").encode() not in stored
            assert urllib.parse.quote_plus(form).encode() not in stored


@pytest.mark.parametrize("status", [200, 400])
def test_refusal_that_quotes_the_request_hides_the_token(
    api: responses.RequestsMock, status: int
) -> None:
    """This function checks that a token quoted in the service's text is not in the error or its chain."""
    token = "made up+token/0123456789=="  # ruff: ignore[hardcoded-password-string] - made up
    encoded = urllib.parse.quote_plus(token)
    body = acknowledgement(f"Bad request {token}, securityToken={encoded}")
    serve(api, lambda _query: (status, body))
    client = EntsoeClient(token)
    with pytest.raises(EntsoeError, match="Bad request") as info:
        client.day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    shown = "".join(traceback.format_exception(info.value))
    assert token not in shown
    assert encoded not in shown


@pytest.mark.parametrize("status", [200, 400, 404])
def test_snapshot_of_an_answer_that_quotes_the_token_hides_it(
    api: responses.RequestsMock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    status: int,
) -> None:
    """This function checks what the required wrapkit version ensures: versions before 0.11.6 store such a token."""
    token = "made up+token/0123456789=="  # ruff: ignore[hardcoded-password-string] - made up
    encoded = [
        urllib.parse.quote_plus(token),
        urllib.parse.quote(token),
        urllib.parse.quote(token, safe=""),
    ]
    # The token has no capital letters, so this changes only %2B to %2b and the like.
    forms = [token, *encoded, *(form.lower() for form in encoded)]
    serve(api, lambda _query: (status, acknowledgement(" | ".join(forms))))
    monkeypatch.setenv("WRAPKIT_SNAPSHOT_DIR", str(tmp_path))
    monkeypatch.setenv("WRAPKIT_SNAPSHOT", "record")
    with pytest.raises(EntsoeError) as info:
        EntsoeClient(token).day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    files = [path for path in tmp_path.rglob("*") if path.is_file()]
    assert files
    stored = "".join(path.read_text(encoding="utf-8") for path in files)
    shown = "".join(traceback.format_exception(info.value))
    for form in forms:
        assert form not in stored
        assert form not in shown


def test_local_time_zone(fake_api: list[dict[str, str]]) -> None:
    """This function checks that ``tz="local"`` converts to the zone's own time and other names pass through."""
    client = EntsoeClient(FAKE_TOKEN)
    local = client.day_ahead_prices("PT", "2020-01-01", "2020-01-02", tz="local")
    assert str(pd.DatetimeIndex(local.index).tz) == "Europe/Lisbon"
    tokyo = client.day_ahead_prices("PT", "2020-01-01", "2020-01-02", tz="Asia/Tokyo")
    assert str(pd.DatetimeIndex(tokyo.index).tz) == "Asia/Tokyo"


def test_spliced_germany_uses_old_zone_before_split(
    fake_api: list[dict[str, str]],
) -> None:
    """This function checks that the DE-AT-LU zone is queried before the 2018 split and DE-LU after it."""
    client = EntsoeClient(FAKE_TOKEN, throttle=0)
    prices = client.day_ahead_prices_spliced("2018-09-01", "2018-11-01")
    domains = [c["in_Domain"] for c in fake_api]
    assert domains == [lookup("DE_AT_LU").code, lookup("DE_LU").code]
    assert fake_api[0]["periodEnd"] == "201809302200"
    assert prices.attrs["area"] == "DE_LU"


def test_errors_do_not_leak_token(api: responses.RequestsMock) -> None:
    """This function checks that a network error message has the token removed."""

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
    """This function checks that HTTP 401 means a rejected token, reported without the token."""
    serve(api, lambda _query: (401, b""))
    with pytest.raises(EntsoeAuthError) as info:
        EntsoeClient(FAKE_TOKEN, throttle=0).day_ahead_prices(
            "FR", "2020-01-01", "2020-01-02"
        )
    assert FAKE_TOKEN not in str(info.value)


def test_transient_errors_are_retried(api: responses.RequestsMock) -> None:
    """This function checks that HTTP 503 and a network error are retried until the request succeeds."""
    failing(api, (503, b""), requests.ConnectionError("reset"))
    prices = EntsoeClient(FAKE_TOKEN, max_retries=2).day_ahead_prices(
        "FR", "2020-01-01", "2020-01-02"
    )
    assert len(prices) == 2


def test_http_error_after_retries(api: responses.RequestsMock) -> None:
    """This function checks that a persistent 5xx ends in EntsoeHTTPError."""
    failing(api, (500, b""), (500, b""))
    with pytest.raises(EntsoeHTTPError, match="HTTP 500"):
        EntsoeClient(FAKE_TOKEN, max_retries=1).day_ahead_prices(
            "FR", "2020-01-01", "2020-01-02"
        )


@pytest.mark.parametrize(
    "body", [b"not xml", ACK_OTHER], ids=["not-xml", "acknowledgement"]
)
def test_http_400_bodies(api: responses.RequestsMock, body: bytes) -> None:
    """This function checks that a 400 reports its acknowledgement, or a plain HTTP error if it has none."""
    failing(api, (400, body))
    with pytest.raises(EntsoeError) as info:
        EntsoeClient(FAKE_TOKEN).day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    expected = EntsoeHTTPError if body == b"not xml" else EntsoeError
    assert type(info.value) is expected


def test_retry_loop_without_attempts_reports_failure() -> None:
    """This function checks that a negative retry count makes no attempt and fails cleanly."""
    client = EntsoeClient(FAKE_TOKEN, max_retries=-1)
    with pytest.raises(EntsoeError, match="after retries"):
        client.day_ahead_prices("FR", "2020-01-01", "2020-01-02")


# -- transport (requests) --------------------------------------------------
def test_default_session_sends_package_user_agent(
    fake_api: list[dict[str, str]], api: responses.RequestsMock
) -> None:
    """This function checks that the session the client creates sends the package User-Agent."""
    client = EntsoeClient(FAKE_TOKEN, throttle=0)
    assert isinstance(client.session, requests.Session)
    client.day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    sent = api.calls[0].request.headers["User-Agent"]
    assert sent == client_module._USER_AGENT
    assert sent.startswith("pyentsoe-client")


def test_caller_session_is_used_as_passed(
    fake_api: list[dict[str, str]], api: responses.RequestsMock
) -> None:
    """This function checks that a caller's session sends the request, and its headers are left alone."""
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
    """This function checks that the client's timeout reaches every request."""
    EntsoeClient(FAKE_TOKEN, timeout=7.5, throttle=0).day_ahead_prices(
        "FR", "2020-01-01", "2020-01-02"
    )
    assert request_kwargs(api.calls[0])["timeout"] == pytest.approx(7.5)


def test_query_string_matches_the_old_encoding(
    fake_api: list[dict[str, str]], api: responses.RequestsMock
) -> None:
    """This function checks that the token comes first, then the parameters, urlencoded as before."""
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
    """This function checks that connection, timeout and truncated-body errors are retried with a WARNING."""
    failing(api, error)
    with caplog.at_level(logging.WARNING, logger="pyentsoe"):
        prices = EntsoeClient(FAKE_TOKEN, max_retries=1).day_ahead_prices(
            "FR", "2020-01-01", "2020-01-02"
        )
    assert len(prices) == 2
    assert len(api.calls) == 2
    assert f"Network error: {error}; retrying in 1.0s (attempt 2 of 2)" in caplog.text


def test_network_error_after_retries_is_redacted(api: responses.RequestsMock) -> None:
    """This function checks that a network error that outlasts the retries is an EntsoeError without the token."""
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
    """This function checks that any other requests failure is an EntsoeError at once, token removed."""
    failing(api, requests.TooManyRedirects(f"redirect loop with {FAKE_TOKEN}"))
    with pytest.raises(EntsoeError, match="redirect loop") as info:
        EntsoeClient(FAKE_TOKEN, max_retries=3).day_ahead_prices(
            "FR", "2020-01-01", "2020-01-02"
        )
    assert type(info.value) is EntsoeError
    assert FAKE_TOKEN not in str(info.value)
    assert len(api.calls) == 1


def test_unregistered_request_never_leaves(api: responses.RequestsMock) -> None:
    """This function checks that with nothing registered, the mock refuses the call instead of the network."""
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
    """This function checks that a period end runs to the start of the next period and instants are kept."""
    assert client_module._end_utc(end) == pd.Timestamp(bound, tz="UTC")


@pytest.mark.parametrize(
    "label", ["2025", 2025, np.int64(2025)], ids=["text", "number", "numpy"]
)
def test_year_as_a_number(
    fake_api: list[dict[str, str]],
    label: Any,  # ruff: ignore[any-type] - dates of several types
) -> None:
    """This function checks that the number 2025 is the year: pandas reads it as nanoseconds since 1970."""
    EntsoeClient(FAKE_TOKEN).day_ahead_prices("FR", label, label)
    assert [(c["periodStart"], c["periodEnd"]) for c in fake_api] == [
        ("202501010000", "202601010000")
    ]


@pytest.mark.parametrize(
    "label",
    [
        "01/11/2026",
        "1.11.2026",
        "01-11-2026 12:00",
        "01/11/26",
        "Nov 26",
        "12:00",
        "06.2024",
        2024.1,
        np.float64(2024.1),
        pd.NaT,
        None,
    ],
)
def test_unclear_dates_are_refused(
    fake_api: list[dict[str, str]],
    label: Any,  # ruff: ignore[any-type] - dates of several types
) -> None:
    """This function checks that a date with two readings, or without a clear year, raises before any request."""
    client = EntsoeClient(FAKE_TOKEN)
    for start, end in ((label, "2027"), ("2020", label)):
        with pytest.raises(ValueError, match="Cannot tell which date"):
            client.day_ahead_prices("FR", start, end)
    assert not fake_api


@pytest.mark.parametrize(
    "label",
    [
        "25/12/2026",
        "12/25/2026",
        "25.12.2026",
        "2026/12/25",
        "20261225",
        20261225,
        "25 Dec 2026",
        dt.date(2026, 12, 25),
        dt.datetime(2026, 12, 25, tzinfo=dt.UTC),
        np.datetime64("2026-12-25"),
    ],
)
def test_dates_with_one_reading_are_accepted(
    label: Any,  # ruff: ignore[any-type] - dates of several types
) -> None:
    """This function checks that a day whose figures allow one date only is read as that day, also as an end."""
    day = pd.Timestamp("2026-12-25", tz="UTC")
    assert client_module._utc(label) == day
    assert client_module._end_utc(label) == day


@pytest.mark.parametrize(
    ("label", "handed_on"),
    [
        ("25/12/2026", "2026-12-25"),
        ("12/25/2026", "2026-12-25"),
        ("5.5.2026", "2026-05-05"),
        ("25-12-2026 14:30", "2026-12-25 14:30"),
        ("2026-12-25", "2026-12-25"),
        ("12/2026", "12/2026"),
    ],
)
def test_wrapkit_gets_days_with_the_year_first(
    monkeypatch: pytest.MonkeyPatch, label: str, handed_on: str
) -> None:
    """This function checks that a day in figures reaches wrapkit's readers in ISO form, whatever they accept."""
    seen: list[str] = []

    def read(text: str) -> pd.Timestamp:
        seen.append(text)
        return pd.Timestamp("2026-01-01")

    monkeypatch.setattr(client_module, "period_start", read)
    monkeypatch.setattr(client_module, "period_end", read)
    client_module._utc(label)
    client_module._end_utc(label)
    assert seen == [handed_on, handed_on]


@pytest.mark.parametrize("label", ["31/02/2026", "25/13/2026", "2026-13", "nonsense"])
def test_dates_that_do_not_exist_are_refused(label: str) -> None:
    """This function checks that text that is no date raises the package's own message, also as an end."""
    for read in (client_module._utc, client_module._end_utc):
        with pytest.raises(ValueError, match=f"Cannot tell which date '{label}' is"):
            read(label)


def test_day_with_the_same_figures_is_clear() -> None:
    """This function checks that ``05/05/2026`` is accepted, as both readings are the same day."""
    assert client_module._utc("05/05/2026") == pd.Timestamp("2026-05-05", tz="UTC")


@pytest.mark.parametrize("start", ["202406", "2024-06"])
def test_month_start_without_dash(fake_api: list[dict[str, str]], start: str) -> None:
    """This function checks that ``start="202406"`` is the start of June 2024, like ``end="202406"``."""
    EntsoeClient(FAKE_TOKEN, throttle=0).day_ahead_prices("FR", start, "202406")
    assert [(c["periodStart"], c["periodEnd"]) for c in fake_api] == [
        ("202406010000", "202407010000")
    ]


def test_year_start_and_end_cover_the_whole_year(
    fake_api: list[dict[str, str]],
) -> None:
    """This function checks that ``("2023", "2023")`` is all of 2023 rather than an empty range."""
    EntsoeClient(FAKE_TOKEN, throttle=0).day_ahead_prices("FR", "2023", "2023")
    assert [(c["periodStart"], c["periodEnd"]) for c in fake_api] == [
        ("202301010000", "202401010000")
    ]


def test_month_end_covers_the_whole_month(fake_api: list[dict[str, str]]) -> None:
    """This function checks that a month end includes that month's last day."""
    EntsoeClient(FAKE_TOKEN, throttle=0).day_ahead_prices("FR", "2023-01", "2023-06")
    assert fake_api[0]["periodStart"] == "202301010000"
    assert fake_api[0]["periodEnd"] == "202307010000"


def test_explicit_end_stays_exclusive(fake_api: list[dict[str, str]]) -> None:
    """This function checks that a full date end is still the exclusive upper instant."""
    EntsoeClient(FAKE_TOKEN, throttle=0).day_ahead_prices(
        "FR", "2023-01-01", "2023-06-30"
    )
    assert fake_api[0]["periodEnd"] == "202306300000"


def test_spliced_year_end_covers_the_whole_year(
    fake_api: list[dict[str, str]],
) -> None:
    """This function checks that the spliced German series honours a year end too."""
    EntsoeClient(FAKE_TOKEN, throttle=0).day_ahead_prices_spliced("2018", "2018")
    assert [c["in_Domain"] for c in fake_api] == [
        lookup("DE_AT_LU").code,
        lookup("DE_LU").code,
    ]
    assert fake_api[-1]["periodEnd"] == "201901010000"


def test_request_logs_without_the_token(
    fake_api: list[dict[str, str]], caplog: pytest.LogCaptureFixture
) -> None:
    """This function checks that request, status and chunk lines are logged, and the token never is."""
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


def test_retries_are_logged_without_the_token(
    api: responses.RequestsMock, caplog: pytest.LogCaptureFixture
) -> None:
    """This function checks that each retry is a WARNING naming the reason, with any URL in it redacted."""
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
    """This function checks that a URL with the token in the query comes out masked."""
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
    """This function checks that urllib3's own DEBUG request line, with the token in the URL, is masked."""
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
    """This function checks that a registered token is masked even when it is not in a query string."""
    canary = "44444444-canary-0000-000000000000"
    EntsoeClient(canary)
    with caplog.at_level(logging.DEBUG, logger="pyentsoe"):
        logging.getLogger("pyentsoe").debug("oops, token was %s", canary)
    assert canary not in caplog.text
    assert "oops, token was ***" in caplog.text


def test_short_tokens_are_not_registered(caplog: pytest.LogCaptureFixture) -> None:
    """This function checks that a tiny token is not masked as plain text, which would mangle other words."""
    EntsoeClient("k")
    with caplog.at_level(logging.DEBUG, logger="pyentsoe"):
        logging.getLogger("pyentsoe").debug("keep kites")
    assert "keep kites" in caplog.text


# -- request limit -----------------------------------------------------------
def count_waits(client: EntsoeClient, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """This function counts the throttle waits of ``client``, one list item per wait."""
    waits: list[int] = []
    original = client._throttle.wait

    def wait() -> None:
        waits.append(1)
        original()

    monkeypatch.setattr(client._throttle, "wait", wait)
    return waits


def test_rate_limit_is_the_published_one() -> None:
    """This function checks that the limit is 400 a minute per token, with its source and read date."""
    limit = pyentsoe.RATE_LIMIT
    assert limit.per_minute == 400
    assert limit.interval == pytest.approx(0.15)
    assert "12783148966036" in limit.source
    assert "2026-12-05" in limit.source


def test_default_throttle_is_slower_than_the_limit() -> None:
    """This function checks that the default keeps 0.2 s between requests, below the limit's 0.15 s."""
    assert EntsoeClient(FAKE_TOKEN).throttle == pytest.approx(0.2)


@pytest.mark.parametrize("throttle", [None, 0], ids=["none", "zero"])
def test_throttle_cannot_be_disabled(throttle: float | None) -> None:
    """This function checks that ``None`` or ``0`` means the limit's own spacing, not no throttle."""
    assert EntsoeClient(FAKE_TOKEN, throttle=throttle).throttle == pytest.approx(0.15)


def test_slower_throttle_is_kept() -> None:
    """This function checks that a longer pause than the limit's is allowed."""
    assert EntsoeClient(FAKE_TOKEN, throttle=1.5).throttle == pytest.approx(1.5)


def test_faster_throttle_raises() -> None:
    """This function checks that asking for more than 400 requests a minute is refused at construction."""
    with pytest.raises(RateLimitError, match="400"):
        EntsoeClient(FAKE_TOKEN, throttle=0.1)


def test_clients_share_one_budget() -> None:
    """This function checks that clients of the same API host draw on one request history."""
    one, two = EntsoeClient(FAKE_TOKEN), EntsoeClient(FAKE_TOKEN, throttle=None)
    other = EntsoeClient(FAKE_TOKEN, base_url="https://example.test/api")
    assert one._throttle._state is two._throttle._state
    assert one._throttle._state is not other._throttle._state


def test_every_attempt_waits_on_the_throttle(
    api: responses.RequestsMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """This function checks that retries wait on the throttle too, not only successful requests."""
    failing(api, (503, b""), requests.ConnectionError("reset"))
    client = EntsoeClient(FAKE_TOKEN, max_retries=2)
    waits = count_waits(client, monkeypatch)
    client.day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    assert len(waits) == 3


def test_every_chunk_waits_and_repeats_are_requested_again(
    fake_api: list[dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """This function checks that each yearly chunk waits on the throttle and a repeat call asks the API again."""
    client = EntsoeClient(FAKE_TOKEN)
    waits = count_waits(client, monkeypatch)
    client.day_ahead_prices("PT", "2018-01-01", "2020-01-01")
    assert len(waits) == len(fake_api) == 2
    client.day_ahead_prices("PT", "2018-01-01", "2020-01-01")
    assert len(waits) == len(fake_api) == 4


def test_http_429_is_not_retried(api: responses.RequestsMock) -> None:
    """This function checks that a 429, a ban of about 10 minutes, raises at once with no retry."""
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
    """This function answers one 503 with ``Retry-After``, then a document, counting the calls."""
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
    api: responses.RequestsMock, wrapkit_sleeps: list[float]
) -> None:
    """This function checks that a 503 with ``Retry-After: 45`` waits 45 s, not the shorter backoff."""
    calls = answer_503(api, "45")
    EntsoeClient(FAKE_TOKEN, max_retries=2).day_ahead_prices(
        "FR", "2020-01-01", "2020-01-02"
    )
    assert len(calls) == 2
    assert 45.0 in wrapkit_sleeps


def test_long_retry_after_is_not_cut_short(api: responses.RequestsMock) -> None:
    """This function checks that a ``Retry-After`` longer than 120 s ends the retries instead."""
    calls = answer_503(api, "600")
    with pytest.raises(EntsoeHTTPError, match="HTTP 503"):
        EntsoeClient(FAKE_TOKEN, max_retries=2).day_ahead_prices(
            "FR", "2020-01-01", "2020-01-02"
        )
    assert len(calls) == 1


# -- wrapkit BaseClient hooks --------------------------------------------------
def test_repr_shows_the_settings() -> None:
    """This function checks that ``repr`` names the base URL, whether a token is set and the timeout."""
    assert repr(EntsoeClient(FAKE_TOKEN)) == (
        "EntsoeClient(base_url='https://web-api.tp.entsoe.eu/api', api_key=set, "
        "timeout=120)"
    )


def test_repr_without_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that a client without a token says so in its ``repr``."""
    monkeypatch.delenv("ENTSOE_API_TOKEN", raising=False)
    assert "api_key=unset" in repr(EntsoeClient())


def test_empty_token_falls_back_to_the_environment(
    monkeypatch: pytest.MonkeyPatch, fake_api: list[dict[str, str]]
) -> None:
    """This function checks that ``token=""`` reads ``ENTSOE_API_TOKEN``, as ``None`` does."""
    monkeypatch.setenv("ENTSOE_API_TOKEN", FAKE_TOKEN)
    EntsoeClient("", throttle=0).day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    assert fake_api[0]["securityToken"] == FAKE_TOKEN


def test_assigned_session_keeps_its_user_agent(
    fake_api: list[dict[str, str]], api: responses.RequestsMock
) -> None:
    """This function checks that a caller's session assigned after construction keeps its own User-Agent."""
    client = EntsoeClient(FAKE_TOKEN, throttle=0)
    session = requests.Session()
    session.headers["User-Agent"] = "my-app/2.0"
    client.session = session
    client.day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    assert api.calls[0].request.headers["User-Agent"] == "my-app/2.0"
    assert len(fake_api) == 1


def test_close_leaves_a_caller_session_open() -> None:
    """This function checks that leaving a ``with`` block closes only a session the client created."""
    session = FakeSession()
    with EntsoeClient(FAKE_TOKEN, session=session) as client:
        assert client.session is session
    assert not session.closed


@pytest.mark.parametrize(
    ("retry_backoff", "waits"),
    [
        (2.0, [1.0, 2.0, 4.0]),
        (3.0, [1.0, 3.0, 9.0]),
        (0.5, [1.0, 0.5, 0.25]),
        (10.0, [1.0, 10.0, 100.0]),
    ],
)
def test_backoff_is_a_power_of_retry_backoff(
    api: responses.RequestsMock,
    wrapkit_sleeps: list[float],
    retry_backoff: float,
    waits: list[float],
) -> None:
    """This function checks that retry number ``k + 1`` waits ``retry_backoff ** k`` seconds, with no jitter or cap."""
    failing(api, (503, b""), (502, b""), requests.ConnectionError("reset"))
    EntsoeClient(
        FAKE_TOKEN, max_retries=3, retry_backoff=retry_backoff
    ).day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    assert len(api.calls) == 4
    assert wrapkit_sleeps == waits


def test_retry_after_is_a_floor_not_a_cap(
    api: responses.RequestsMock, wrapkit_sleeps: list[float]
) -> None:
    """This function checks that the wait is the larger of the backoff and a 503's ``Retry-After``."""
    answers = [503, 503, 200]

    def callback(
        _request: requests.PreparedRequest,
    ) -> tuple[int, dict[str, str], bytes]:
        status = answers.pop(0)
        if status == 503:
            return status, {"Retry-After": "2"}, b""
        return status, {}, day_document(pd.Timestamp("2020-01-01", tz="UTC"))

    api.add_callback(responses.GET, client_module.DEFAULT_BASE_URL, callback=callback)
    EntsoeClient(FAKE_TOKEN, max_retries=2, retry_backoff=5.0).day_ahead_prices(
        "FR", "2020-01-01", "2020-01-02"
    )
    assert not answers
    assert wrapkit_sleeps == [2.0, 5.0]


def test_retry_settings_changed_later_apply(
    api: responses.RequestsMock, wrapkit_sleeps: list[float]
) -> None:
    """This function checks that ``max_retries`` and ``retry_backoff`` are read for every request."""
    client = EntsoeClient(FAKE_TOKEN, max_retries=0)
    client.max_retries, client.retry_backoff = 2, 3.0
    failing(api, (500, b""), (500, b""))
    client.day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    assert len(api.calls) == 3
    assert wrapkit_sleeps == [1.0, 3.0]


@pytest.mark.parametrize("retry_backoff", [0.0, -2.0, float("nan")])
def test_backoff_must_be_positive(
    api: responses.RequestsMock, retry_backoff: float
) -> None:
    """This function checks that a ``retry_backoff`` that is not positive is refused, then or later."""
    with pytest.raises(ValueError, match=r"^retry_backoff must be positive, got "):
        EntsoeClient(FAKE_TOKEN, retry_backoff=retry_backoff)
    client = EntsoeClient(FAKE_TOKEN)
    client.retry_backoff = retry_backoff
    with pytest.raises(ValueError, match=r"^retry_backoff must be positive, got "):
        client.day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    assert not api.calls


def test_long_retry_after_on_the_last_attempt_is_not_logged(
    api: responses.RequestsMock, caplog: pytest.LogCaptureFixture
) -> None:
    """This function checks that a ``Retry-After`` above 120 s with no retry left logs no WARNING either."""
    answer_503(api, "600")
    with (
        caplog.at_level(logging.WARNING, logger="pyentsoe"),
        pytest.raises(EntsoeHTTPError, match=r"^ENTSO-E returned HTTP 503$"),
    ):
        EntsoeClient(FAKE_TOKEN, max_retries=0).day_ahead_prices(
            "FR", "2020-01-01", "2020-01-02"
        )
    assert not caplog.records


def test_long_retry_after_is_not_logged(
    api: responses.RequestsMock, caplog: pytest.LogCaptureFixture
) -> None:
    """This function checks that giving up on a ``Retry-After`` above 120 s logs no WARNING."""
    answer_503(api, "600")
    with (
        caplog.at_level(logging.WARNING, logger="pyentsoe"),
        pytest.raises(EntsoeHTTPError),
    ):
        EntsoeClient(FAKE_TOKEN).day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    assert not caplog.records


def test_certificate_errors_are_retried(api: responses.RequestsMock) -> None:
    """This function checks that a failed certificate check is retried like any other network error."""
    cause = ssl.SSLCertVerificationError("certificate verify failed")
    failing(api, requests.exceptions.SSLError(cause))
    prices = EntsoeClient(FAKE_TOKEN, max_retries=1).day_ahead_prices(
        "FR", "2020-01-01", "2020-01-02"
    )
    assert len(prices) == 2
    assert len(api.calls) == 2


def test_negative_retries_send_nothing(api: responses.RequestsMock) -> None:
    """This function checks that a negative ``max_retries`` raises before any request is made."""
    with pytest.raises(EntsoeError, match=r"^ENTSO-E request failed after retries"):
        EntsoeClient(FAKE_TOKEN, max_retries=-1).day_ahead_prices(
            "FR", "2020-01-01", "2020-01-02"
        )
    assert not api.calls


def test_answer_lines_give_status_timing_and_size(
    api: responses.RequestsMock, caplog: pytest.LogCaptureFixture
) -> None:
    """This function checks that every answer is logged once at DEBUG, a success also with its size in bytes."""
    failing(api, (503, b""))
    with caplog.at_level(logging.DEBUG, logger="pyentsoe"):
        EntsoeClient(FAKE_TOKEN).day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    size = len(day_document(pd.Timestamp("2020-01-01", tz="UTC")))
    answers = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.DEBUG and r.getMessage().startswith("HTTP ")
    ]
    assert len(answers) == 2
    assert re.fullmatch(r"HTTP 503 in \d+\.\d\ds", answers[0])
    assert re.fullmatch(rf"HTTP 200 in \d+\.\d\ds, {size} bytes", answers[1])


def test_hosts_with_different_ports_have_their_own_budget() -> None:
    """This function checks that the throttle is shared by host and port, as the base URL gives them."""
    one = EntsoeClient(FAKE_TOKEN)
    other = EntsoeClient(FAKE_TOKEN, base_url="https://web-api.tp.entsoe.eu:8443/api")
    assert one._throttle._state is not other._throttle._state


def test_caller_session_with_requests_default_agent_gets_the_package_one(
    fake_api: list[dict[str, str]], api: responses.RequestsMock
) -> None:
    """This function checks that a caller's session still on ``python-requests/x.y`` sends the package's."""
    session = requests.Session()
    EntsoeClient(FAKE_TOKEN, throttle=0, session=session).day_ahead_prices(
        "FR", "2020-01-01", "2020-01-02"
    )
    assert api.calls[0].request.headers["User-Agent"] == client_module._USER_AGENT
    assert session.headers["User-Agent"] == requests.utils.default_user_agent()
    assert len(fake_api) == 1


def test_own_session_carries_the_user_agent() -> None:
    """This function checks that the session the client creates holds the package User-Agent itself."""
    client = EntsoeClient(FAKE_TOKEN)
    assert client.session.headers["User-Agent"] == client_module._USER_AGENT
    assert client.user_agent == client_module._USER_AGENT
