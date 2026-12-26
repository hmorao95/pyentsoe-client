"""This module tests :mod:`pyentsoe.parse` without the network."""

from __future__ import annotations  # For postponed evaluation of annotations

import re  # For matching a refusal's text

import pandas as pd  # For the expected timestamps and steps
import pytest  # For raises checks and parametrisation

from fakes import (
    ACK_OTHER,  # For an error acknowledgement
    REFUSALS,  # For the refusals that carry the code of an empty answer
    acknowledgement,  # For the API's error document
    document,  # For wrapping time series in a document
    period,  # For building periods
    time_series,  # For building time series
)
from pyentsoe import (
    EntsoeError,  # For the parse errors expected
    NoMatchingDataError,  # For the no-data error
    parse_prices,  # For the parser under test
)
from pyentsoe.parse import (
    parse_price_table,  # For the prices with their currency
    resolution_to_offset,  # For the resolution parser under test
)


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


def test_prices_in_another_currency_warn_and_are_not_converted() -> None:
    """This function checks that a non-euro document warns with its currency, and a euro one does not."""
    hour = period("2021-06-01T00:00Z", "2021-06-01T01:00Z", "PT60M", [(1, 195.58)])
    with pytest.warns(UserWarning, match="prices are in BGN, not only EUR"):
        assert list(parse_prices(document(time_series(hour, currency="BGN")))) == [
            195.58
        ]
    # pytest turns any warning into an error, so these two must not warn.
    assert list(parse_prices(document(time_series(hour, currency="EUR")))) == [195.58]
    assert list(parse_prices(document(time_series(hour)))) == [195.58]


def test_currency_follows_the_series_that_supplies_the_price() -> None:
    """This function checks that where series overlap, a row has the currency of the price that is kept."""
    span = ("2021-06-01T00:00Z", "2021-06-01T01:00Z")
    hourly = time_series(period(*span, "PT60M", [(1, 200)]), currency="BGN")
    quarters = time_series(period(*span, "PT15M", [(1, 100)]), currency="EUR")
    table = parse_price_table(document(hourly, quarters))
    assert list(table["price"]) == [100] * 4
    assert list(table["currency"]) == ["EUR"] * 4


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


# -- day-ahead and intraday auctions in one answer ------------------------------
# Every recorded answer names the contract type of each series: A01 for the
# day-ahead auction, A07 for an intraday one. The prices below are made up. A test
# named "recorded layout" has the series of a day in the order of a recorded answer;
# one named "made up" has a case that no recorded answer shows.
def auction(
    price: float,
    span: tuple[str, str],
    resolution: str = "PT15M",
    contract: str | None = "A01",
    sequence: int | None = None,
) -> str:
    """This function builds one auction's series, with the same price in every period."""
    return time_series(
        period(*span, resolution, [(1, price)]),
        contract=contract,
        sequence=sequence,
    )


def intraday(price: float, span: tuple[str, str]) -> list[str]:
    """This function builds the three intraday auctions of a day; the third covers its second half."""
    noon = span[1].replace("T23:00Z", "T11:00Z")
    return [
        auction(price, span, contract="A07", sequence=1),
        auction(price + 1, span, contract="A07", sequence=2),
        auction(price + 2, (noon, span[1]), contract="A07", sequence=3),
    ]


FIRST = ("2026-11-25T23:00Z", "2026-11-26T23:00Z")
SECOND = ("2026-11-26T23:00Z", "2026-11-27T23:00Z")
THIRD = ("2026-11-27T23:00Z", "2026-11-28T23:00Z")


def test_recorded_layout_day_ahead_first_then_three_intraday_auctions() -> None:
    """This function checks that a day listed as in the recorded Spanish and Czech answers gives its day-ahead prices."""
    prices = parse_prices(
        document(
            auction(100, FIRST),
            *intraday(1, FIRST),
            auction(200, SECOND),
            *intraday(5, SECOND),
        )
    )
    assert list(prices) == [100] * 96 + [200] * 96


def test_made_up_order_with_the_intraday_auctions_first() -> None:
    """This function checks that the day-ahead price is returned wherever its series stands."""
    day_ahead = auction(100, FIRST)
    prices = parse_prices(document(*intraday(1, FIRST), day_ahead))
    assert list(prices) == [100] * 96


def test_made_up_hourly_day_ahead_beside_quarter_hour_intraday() -> None:
    """This function checks that a finer intraday series does not replace the hourly day-ahead prices."""
    day_ahead = auction(100, FIRST, "PT60M")
    prices = parse_prices(document(day_ahead, *intraday(1, FIRST)))
    assert list(prices) == [100] * 24


def test_made_up_days_with_intraday_prices_only_are_missing_with_a_warning() -> None:
    """This function checks that such days are left out, and named in one stretch in the warning."""
    xml = document(auction(100, FIRST), *intraday(5, SECOND), *intraday(9, THIRD))
    with pytest.warns(UserWarning, match="No day-ahead prices") as caught:
        prices = parse_prices(xml)
    assert list(prices) == [100] * 96
    assert len(caught) == 1
    assert str(caught[0].message) == (
        "No day-ahead prices from 2026-11-26 23:00 to 2026-11-28 23:00 UTC. The "
        "answer has intraday auction prices there; they are not returned."
    )


def test_made_up_answer_with_intraday_prices_only_means_no_data() -> None:
    """This function checks that an answer without any day-ahead series is empty, not filled."""
    with (
        pytest.warns(UserWarning, match="2026-11-25 23:00 to 2026-11-26 23:00 UTC"),
        pytest.raises(NoMatchingDataError),
    ):
        parse_prices(document(*intraday(1, FIRST)))


@pytest.mark.parametrize("contract", [None, "", " A01 "])
def test_made_up_series_without_a_contract_type_is_kept(contract: str | None) -> None:
    """This function checks that only a series that names another contract type is left out."""
    prices = parse_prices(
        document(auction(100, FIRST, contract=contract), *intraday(1, FIRST))
    )
    assert list(prices) == [100] * 96


@pytest.mark.parametrize(
    ("start", "end", "hours"),
    [
        ("2026-03-28T23:00Z", "2026-03-29T22:00Z", 23),
        ("2026-10-24T22:00Z", "2026-10-25T23:00Z", 25),
    ],
    ids=["spring", "autumn"],
)
@pytest.mark.parametrize(("resolution", "per_hour"), [("PT60M", 1), ("PT15M", 4)])
def test_clock_change_days_have_23_and_25_hours(
    start: str, end: str, hours: int, resolution: str, per_hour: int
) -> None:
    """This function checks the days on which the clocks change, hourly and in quarter hours."""
    prices = parse_prices(
        document(
            auction(100, (start, end), resolution),
            auction(1, (start, end), contract="A07", sequence=1),
        )
    )
    assert list(prices) == [100] * hours * per_hour
    assert prices.index[0] == pd.Timestamp(start)
    assert prices.index[-1] == pd.Timestamp(end) - pd.Timedelta(hours=1) / per_hour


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


@pytest.mark.parametrize(
    "text",
    [
        "No matching data found",
        "No matching data found for Data item ENERGY_PRICES [12.1.D] (10YCZ-CEPS-----N)",
        "\n  no Matching\n data found.\n",
    ],
    ids=["recorded", "recorded-with-item", "made-up-case-and-spaces"],
)
def test_no_matching_data_texts_mean_no_data(text: str) -> None:
    """This function checks that the service's text for an empty answer is recognised in every form."""
    with pytest.raises(NoMatchingDataError, match=r"(?i)matching"):
        parse_prices(acknowledgement(text))


@pytest.mark.parametrize("text", REFUSALS.values(), ids=REFUSALS)
def test_recorded_refusals_with_code_999_are_errors(text: str) -> None:
    """This function checks that a refusal is not read as "no data", and that its text is shown."""
    with pytest.raises(EntsoeError, match=re.escape(text.strip())) as info:
        parse_prices(acknowledgement(text))
    assert not isinstance(info.value, NoMatchingDataError)
    assert "\n" not in str(info.value)


@pytest.mark.parametrize("text", [None, "", "  "], ids=["none", "empty", "blank"])
def test_made_up_code_999_without_a_text_is_an_error(text: str | None) -> None:
    """This function checks that the code alone does not count as "no data"."""
    with pytest.raises(EntsoeError, match=r"\(reason 999\): no text given$") as info:
        parse_prices(acknowledgement(text))
    assert not isinstance(info.value, NoMatchingDataError)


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
