"""Offline tests: the network is replaced by canned XML documents."""

from __future__ import annotations

import io
import urllib.error
import urllib.parse
from email.message import Message

import pandas as pd
import pytest

from pyentsoe import (
    EntsoeAuthError,
    EntsoeClient,
    EntsoeError,
    NoMatchingDataError,
    lookup,
    parse_prices,
)
from pyentsoe.client import year_chunks
from pyentsoe.parse import resolution_to_offset

NS = "urn:iec62325.351:tc57wg16:451-3:publicationdocument:7:3"
FAKE_TOKEN = "00000000-test-token-0000-000000000000"


def period(start: str, end: str, resolution: str, points: list[tuple[int, float]]) -> str:
    body = "".join(
        f"<Point><position>{p}</position><price.amount>{v}</price.amount></Point>"
        for p, v in points
    )
    return (
        f"<Period><timeInterval><start>{start}</start><end>{end}</end></timeInterval>"
        f"<resolution>{resolution}</resolution>{body}</Period>"
    )


def document(*series: str) -> bytes:
    inner = "".join(series)
    return f'<Publication_MarketDocument xmlns="{NS}">{inner}</Publication_MarketDocument>'.encode()


def time_series(*periods: str, sequence: int | None = None) -> str:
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


def http_error(url: str, code: int, body: bytes) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, "error", Message(), io.BytesIO(body))


# -- parsing ---------------------------------------------------------------
def test_hourly_prices_parse_to_utc_series():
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


def test_a03_curve_fills_omitted_points_forward():
    # Positions 2 and 3 are omitted because they repeat the value at position 1.
    xml = document(
        time_series(period("2024-05-01T22:00Z", "2024-05-02T02:00Z", "PT60M", [(1, 50), (4, 70)]))
    )
    assert list(parse_prices(xml)) == [50, 50, 50, 70]


def test_quarter_hour_resolution():
    xml = document(
        time_series(
            period(
                "2025-10-01T22:00Z", "2025-10-01T23:00Z", "PT15M", [(1, 1), (2, 2), (3, 3), (4, 4)]
            )
        )
    )
    prices = parse_prices(xml)
    assert len(prices) == 4
    assert prices.index[1] - prices.index[0] == pd.Timedelta(minutes=15)


def test_only_first_classification_sequence_is_kept():
    first = time_series(
        period("2024-01-01T00:00Z", "2024-01-01T02:00Z", "PT60M", [(1, 5), (2, 6)]), sequence=1
    )
    second = time_series(
        period("2024-01-01T00:00Z", "2024-01-01T02:00Z", "PT60M", [(1, 99), (2, 99)]), sequence=2
    )
    assert list(parse_prices(document(second, first))) == [5, 6]


def test_acknowledgement_999_means_no_data():
    with pytest.raises(NoMatchingDataError):
        parse_prices(ACK_999)


def test_resolution_parser():
    assert resolution_to_offset("PT60M") == pd.Timedelta(hours=1)
    assert resolution_to_offset("PT1H") == pd.Timedelta(hours=1)
    with pytest.raises(EntsoeError):
        resolution_to_offset("P1D")


# -- areas and chunks ----------------------------------------------------------
def test_lookup_by_name_and_code():
    assert lookup("PT").code == "10YPT-REN------W"
    assert lookup("10YPT-REN------W").tz == "Europe/Lisbon"
    with pytest.raises(KeyError):
        lookup("XX")


def test_year_chunks_split_at_utc_new_year():
    chunks = year_chunks(pd.Timestamp("2015-06-01", tz="UTC"), pd.Timestamp("2017-03-01", tz="UTC"))
    assert [c[0].strftime("%Y-%m-%d") for c in chunks] == ["2015-06-01", "2016-01-01", "2017-01-01"]
    assert chunks[-1][1] == pd.Timestamp("2017-03-01", tz="UTC")


# -- client with a fake network ----------------------------------------------
class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


@pytest.fixture
def fake_api(monkeypatch):
    """Serve one hourly day per request, keyed on periodStart; record queries."""
    calls: list[dict[str, str]] = []

    def urlopen(request, timeout=None):
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(request.full_url).query))
        calls.append(query)
        start = pd.Timestamp(query["periodStart"], tz="UTC")
        if start.year == 2016:
            raise http_error(request.full_url, 400, ACK_999)
        end = start + pd.Timedelta(hours=2)
        xml = document(
            time_series(
                period(
                    start.strftime("%Y-%m-%dT%H:%MZ"),
                    end.strftime("%Y-%m-%dT%H:%MZ"),
                    "PT60M",
                    [(1, start.year), (2, start.year)],
                )
            )
        )
        return FakeResponse(xml)

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    return calls


def test_missing_token_raises(monkeypatch):
    monkeypatch.delenv("ENTSOE_API_TOKEN", raising=False)
    with pytest.raises(EntsoeAuthError):
        EntsoeClient().day_ahead_prices("FR", "2020-01-01", "2020-01-02")


def test_token_from_environment_is_sent(monkeypatch, fake_api):
    monkeypatch.setenv("ENTSOE_API_TOKEN", FAKE_TOKEN)
    EntsoeClient(throttle=0).day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    assert fake_api[0]["securityToken"] == FAKE_TOKEN
    assert fake_api[0]["in_Domain"] == lookup("FR").code


def test_repr_hides_token():
    assert FAKE_TOKEN not in repr(EntsoeClient(FAKE_TOKEN))


def test_multi_year_request_is_chunked_and_skips_empty_years(fake_api):
    client = EntsoeClient(FAKE_TOKEN, throttle=0)
    prices = client.day_ahead_prices("ES", "2015-01-01", "2018-01-01")
    assert [c["periodStart"][:4] for c in fake_api] == ["2015", "2016", "2017"]
    assert sorted(set(prices)) == [2015, 2017]  # 2016 answered "no matching data"


def test_cache_avoids_second_request(fake_api, tmp_path):
    client = EntsoeClient(FAKE_TOKEN, cache_dir=tmp_path, throttle=0)
    first = client.day_ahead_prices("PT", "2020-01-01", "2020-01-02")
    second = client.day_ahead_prices("PT", "2020-01-01", "2020-01-02")
    assert len(fake_api) == 1
    pd.testing.assert_series_equal(first, second)
    for path in tmp_path.iterdir():
        assert FAKE_TOKEN not in path.name
        assert FAKE_TOKEN.encode() not in path.read_bytes()


def test_spliced_germany_uses_old_zone_before_split(fake_api):
    client = EntsoeClient(FAKE_TOKEN, throttle=0)
    client.day_ahead_prices_spliced("2018-09-01", "2018-11-01")
    domains = [c["in_Domain"] for c in fake_api]
    assert domains == [lookup("DE_AT_LU").code, lookup("DE_LU").code]
    assert fake_api[0]["periodEnd"] == "201809302200"


def test_errors_do_not_leak_token(monkeypatch):
    def urlopen(request, timeout=None):
        raise urllib.error.URLError(f"cannot reach {request.full_url}")

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    client = EntsoeClient(FAKE_TOKEN, max_retries=0, throttle=0)
    with pytest.raises(EntsoeError) as info:
        client.day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    assert FAKE_TOKEN not in str(info.value)


def test_http_401_is_auth_error(monkeypatch):
    def urlopen(request, timeout=None):
        raise http_error(request.full_url, 401, b"")

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    with pytest.raises(EntsoeAuthError) as info:
        EntsoeClient(FAKE_TOKEN, throttle=0).day_ahead_prices("FR", "2020-01-01", "2020-01-02")
    assert FAKE_TOKEN not in str(info.value)
