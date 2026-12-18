"""This module tests :mod:`pyentsoe.parse` without the network."""

from __future__ import annotations  # For postponed evaluation of annotations

import pandas as pd  # For the expected timestamps and steps
import pytest  # For raises checks and parametrisation

from fakes import (
    ACK_999,  # For the no-data acknowledgement
    ACK_OTHER,  # For an error acknowledgement
    document,  # For wrapping time series in a document
    period,  # For building periods
    time_series,  # For building time series
)
from pyentsoe import (
    EntsoeError,  # For the parse errors expected
    NoMatchingDataError,  # For the no-data error
    parse_prices,  # For the parser under test
)
from pyentsoe.parse import resolution_to_offset  # For the resolution parser under test


# -- parsing ---------------------------------------------------------------
def test_hourly_prices_parse_to_utc_series() -> None:
    """This function checks that hourly points become a UTC-indexed series."""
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
    """This function checks that positions 2 and 3, omitted because they repeat position 1, are filled forward."""
    xml = document(
        time_series(
            period(
                "2024-05-01T22:00Z", "2024-05-02T02:00Z", "PT60M", [(1, 50), (4, 70)]
            )
        )
    )
    assert list(parse_prices(xml)) == [50, 50, 50, 70]


def test_quarter_hour_resolution() -> None:
    """This function checks that 15-minute periods are parsed on a 15-minute grid."""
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
    """This function checks that sequence 2 is dropped when sequence 1 covers the same hours."""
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
    """This function checks that a quarter-hour series keeps its own ``:00`` prices next to an hourly one."""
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
    """This function checks that a point without a price is ignored and filled forward."""
    xml = document(
        time_series(
            period("2024-01-01T00:00Z", "2024-01-01T02:00Z", "PT60M", [(1, 5)]).replace(
                "</Period>", "<Point><position>2</position></Point></Period>"
            )
        )
    )
    assert list(parse_prices(xml)) == [5, 5]


def test_period_without_interval_is_an_error() -> None:
    """This function checks that a period with no time interval cannot be placed on a grid."""
    xml = document(time_series("<Period><resolution>PT60M</resolution></Period>"))
    with pytest.raises(EntsoeError, match="time interval"):
        parse_prices(xml)


def test_document_without_points_means_no_data() -> None:
    """This function checks that a document with no time series raises NoMatchingDataError."""
    with pytest.raises(NoMatchingDataError):
        parse_prices(document())


def test_acknowledgement_999_means_no_data() -> None:
    """This function checks that reason code 999 is the API's "no matching data"."""
    with pytest.raises(NoMatchingDataError):
        parse_prices(ACK_999)


def test_other_acknowledgement_is_an_error() -> None:
    """This function checks that any other reason code is reported with its text."""
    with pytest.raises(EntsoeError, match="Bad domain") as info:
        parse_prices(ACK_OTHER)
    assert not isinstance(info.value, NoMatchingDataError)


def test_resolution_parser() -> None:
    """This function checks that minutes and hours parse and days do not."""
    assert resolution_to_offset("PT60M") == pd.Timedelta(hours=1)
    assert resolution_to_offset("PT1H") == pd.Timedelta(hours=1)
    with pytest.raises(EntsoeError):
        resolution_to_offset("P1D")
