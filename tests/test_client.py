"""
Offline tests for :mod:`pyentsoe`.

The network is replaced by canned XML documents: ``urllib.request.urlopen`` is
monkeypatched, so every code path below :meth:`EntsoeClient.raw` runs for real
and no test ever calls the API.
"""

from __future__ import annotations

import io
import json
import runpy
import urllib.error
import urllib.parse
import urllib.request
from email.message import Message
from pathlib import Path
from typing import TYPE_CHECKING

import fire
import pandas as pd
import pytest

import pyentsoe
from pyentsoe import (
    EntsoeAuthError,
    EntsoeClient,
    EntsoeError,
    EntsoeHTTPError,
    NoMatchingDataError,
    cli,
    lookup,
    parse_prices,
)
from pyentsoe.client import year_chunks
from pyentsoe.parse import resolution_to_offset

if TYPE_CHECKING:
    from collections.abc import Callable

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


def http_error(url: str, code: int, body: bytes) -> urllib.error.HTTPError:
    """Build an ``HTTPError`` carrying ``body``."""
    return urllib.error.HTTPError(url, code, "error", Message(), io.BytesIO(body))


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


# urlopen returns a context manager that yields the response; io.BytesIO is one
# (``__enter__`` returns the buffer, ``__exit__`` closes it).
FakeResponse = io.BytesIO


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make retries and throttling instant."""
    monkeypatch.setattr("time.sleep", lambda _seconds: None)


@pytest.fixture
def fake_api(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    """Serve one hourly day per request, keyed on periodStart; record queries."""
    calls: list[dict[str, str]] = []

    def urlopen(
        request: urllib.request.Request, timeout: float | None = None
    ) -> FakeResponse:
        query = dict(
            urllib.parse.parse_qsl(urllib.parse.urlsplit(request.full_url).query)
        )
        calls.append(query)
        start = pd.Timestamp(query["periodStart"], tz="UTC")
        if start.year == 2016:
            raise http_error(request.full_url, 400, ACK_999)
        return FakeResponse(day_document(start))

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    return calls


def failing_urlopen(*errors: Exception) -> Callable[..., FakeResponse]:
    """Return a fake ``urlopen`` that raises ``errors`` in turn, then succeeds."""
    queue = list(errors)

    def urlopen(
        request: urllib.request.Request, timeout: float | None = None
    ) -> FakeResponse:
        if queue:
            raise queue.pop(0)
        return FakeResponse(day_document(pd.Timestamp("2020-01-01", tz="UTC")))

    return urlopen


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


def test_errors_do_not_leak_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """A network error message has the token removed."""

    def urlopen(
        request: urllib.request.Request, timeout: float | None = None
    ) -> FakeResponse:
        msg = f"cannot reach {request.full_url}"
        raise urllib.error.URLError(msg)

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    client = EntsoeClient(FAKE_TOKEN, max_retries=0, throttle=0)
    with pytest.raises(EntsoeError) as info:
        client.day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    assert FAKE_TOKEN not in str(info.value)


def test_http_401_is_auth_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """HTTP 401 means a rejected token, reported without the token."""

    def urlopen(
        request: urllib.request.Request, timeout: float | None = None
    ) -> FakeResponse:
        raise http_error(request.full_url, 401, b"")

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    with pytest.raises(EntsoeAuthError) as info:
        EntsoeClient(FAKE_TOKEN, throttle=0).day_ahead_prices(
            "FR", "2020-01-01", "2020-01-02"
        )
    assert FAKE_TOKEN not in str(info.value)


def test_transient_errors_are_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """HTTP 503 and a network error are retried until the request succeeds."""
    url = "https://example.invalid"
    monkeypatch.setattr(
        "urllib.request.urlopen",
        failing_urlopen(http_error(url, 503, b""), urllib.error.URLError("reset")),
    )
    prices = EntsoeClient(FAKE_TOKEN, max_retries=2).day_ahead_prices(
        "FR", "2020-01-01", "2020-01-02"
    )
    assert len(prices) == 2


def test_http_error_after_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """A persistent 5xx ends in EntsoeHTTPError."""
    error = http_error("https://example.invalid", 500, b"")
    monkeypatch.setattr("urllib.request.urlopen", failing_urlopen(error, error))
    with pytest.raises(EntsoeHTTPError, match="HTTP 500"):
        EntsoeClient(FAKE_TOKEN, max_retries=1).day_ahead_prices(
            "FR", "2020-01-01", "2020-01-02"
        )


@pytest.mark.parametrize(
    "body", [b"not xml", ACK_OTHER], ids=["not-xml", "acknowledgement"]
)
def test_http_400_bodies(monkeypatch: pytest.MonkeyPatch, body: bytes) -> None:
    """A 400 reports its acknowledgement, or a plain HTTP error if it has none."""
    error = http_error("https://example.invalid", 400, body)
    monkeypatch.setattr("urllib.request.urlopen", failing_urlopen(error))
    with pytest.raises(EntsoeError) as info:
        EntsoeClient(FAKE_TOKEN).day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    expected = EntsoeHTTPError if body == b"not xml" else EntsoeError
    assert type(info.value) is expected


def test_retry_loop_without_attempts_reports_failure() -> None:
    """A negative retry count makes no attempt and fails cleanly."""
    client = EntsoeClient(FAKE_TOKEN, max_retries=-1)
    with pytest.raises(EntsoeError, match="after retries"):
        client.day_ahead_prices("FR", "2020-01-01", "2020-01-02")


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
