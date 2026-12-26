"""This module tests :mod:`pyentsoe._frames`: tidy output, polars, Parquet and incremental updates."""

from __future__ import annotations  # For postponed evaluation of annotations

import logging  # For the captured log level
import sys  # For hiding polars from imports
from pathlib import Path  # For file paths
from typing import TYPE_CHECKING  # For imports needed only by the type checker

import pandas as pd  # For the expected types and values
import pytest  # For fixtures, skips and parametrisation
from wrapkit.incremental import SchemaChangeError  # For the shape-change error

from fakes import (
    FAKE_TOKEN,  # For the dummy token
    document,  # For wrapping time series in a document
    period,  # For building periods
    serve,  # For answering the API's GETs
    time_series,  # For building time series
)
from pyentsoe import (
    EntsoeClient,  # For the client under test
)
from pyentsoe._frames import finish_tidy  # For the tidy helper  # ruff: ignore[import-private-name] - tests exercise the helper directly

if TYPE_CHECKING:
    import responses  # For the HTTP mock's type

# -- tidy, polars, parquet and incremental updates ------------------------


def test_default_output_is_unchanged(
    price_api: list[float], entsoe: EntsoeClient
) -> None:
    """This function checks that without the switches the method still returns the price series."""
    prices = entsoe.day_ahead_prices("PT", "2020-01-01", "2020-01-02")
    assert isinstance(prices, pd.Series)
    assert prices.name == "price"
    assert list(prices) == [10.0, 20.0, 30.0]


def test_tidy_columns_dtypes_and_utc_dates(
    price_api: list[float], entsoe: EntsoeClient
) -> None:
    """This function checks that tidy=True gives date (UTC, naive), area, value and unit, and tz is ignored."""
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


def test_tidy_unit_is_the_published_currency(
    leva_api: None, entsoe: EntsoeClient
) -> None:
    """This function checks that the tidy unit names each row's currency, without a warning."""
    frame = entsoe.day_ahead_prices("BG", "2025-06-01", "2026-06-01", tidy=True)
    assert list(frame["unit"]) == ["BGN/MWh"] * 2 + ["EUR/MWh"] * 2
    assert set(frame["value"]) == {100.0}


def test_plain_prices_in_another_currency_warn(
    leva_api: None, entsoe: EntsoeClient, tmp_path: Path
) -> None:
    """This function checks that every output without a unit warns, at the caller's line, and keeps the numbers."""
    args = ("BG", "2025-06-01", "2026-06-01")
    with pytest.warns(UserWarning, match="for BG are in BGN and EUR") as caught:
        prices = entsoe.day_ahead_prices(*args)
    assert [Path(w.filename).name for w in caught] == ["test_frames.py"]
    assert prices.name == "price"
    assert list(prices) == [100.0] * 4
    with pytest.warns(UserWarning, match="BGN"):
        entsoe.update_csv(tmp_path / "bg.csv", *args)
    with pytest.warns(UserWarning, match="BGN"):
        entsoe.to_parquet(tmp_path / "bg.parquet", *args)


def test_plain_prices_in_euros_do_not_warn(
    leva_api: None, entsoe: EntsoeClient
) -> None:
    """This function checks that a range published in euros gives no warning (pytest would raise it)."""
    prices = entsoe.day_ahead_prices("BG", "2026-01-01", "2026-06-01")
    assert list(prices) == [100.0] * 2


@pytest.mark.parametrize("tidy", [False, True])
def test_made_up_day_with_intraday_prices_only_is_not_stored(
    api: responses.RequestsMock, entsoe: EntsoeClient, tmp_path: Path, *, tidy: bool
) -> None:
    """This function checks that no file gets intraday prices, and that the warning names the zone and the day."""
    days = [("2026-11-26T00:00Z", "2026-11-27T00:00Z")]
    days.append(("2026-11-27T00:00Z", "2026-11-28T00:00Z"))
    xml = document(
        time_series(period(*days[0], "PT15M", [(1, 100.0)]), contract="A01"),
        *(
            time_series(period(*day, "PT15M", [(1, 1.0)]), contract="A07", sequence=1)
            for day in days
        ),
    )
    serve(api, lambda _query: (200, xml))
    args = ("ES", "2026-11-26", "2026-11-28")
    message = "for ES from 2026-11-27 00:00 to 2026-11-28 00:00 UTC"
    with pytest.warns(UserWarning, match=message) as caught:
        entsoe.update_csv(tmp_path / "es.csv", *args, tidy=tidy)
    assert [Path(w.filename).name for w in caught] == ["test_frames.py"]
    with pytest.warns(UserWarning, match=message):
        entsoe.to_parquet(tmp_path / "es.parquet", *args, tidy=tidy)
    value = "value" if tidy else "price"
    assert list(pd.read_csv(tmp_path / "es.csv")[value]) == [100.0] * 96
    assert list(pd.read_parquet(tmp_path / "es.parquet")[value]) == [100.0] * 96


def test_tidy_coerces_non_numeric_and_sorts() -> None:
    """This function checks that non-numeric values become NaN and rows sort by the dimensions, then date."""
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
    """This function checks that the spliced German series is a single ``DE_LU`` area in the tidy shape."""
    monkeypatch.setenv("ENTSOE_API_TOKEN", FAKE_TOKEN)
    frame = EntsoeClient().day_ahead_prices_spliced(
        "2018-09-30", "2018-10-02", tidy=True
    )
    assert set(frame["area"]) == {"DE_LU"}
    assert frame["date"].is_monotonic_increasing


def test_as_polars(price_api: list[float], entsoe: EntsoeClient) -> None:
    """This function checks that as_polars returns polars frames in both shapes."""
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
    """This function checks that a missing polars install raises an ImportError naming the extra."""
    monkeypatch.setitem(sys.modules, "polars", None)
    with pytest.raises(ImportError, match=r'pip install "pyentsoe-client\[polars\]"'):
        entsoe.day_ahead_prices("PT", "2020-01-01", "2020-01-02", as_polars=True)


@pytest.mark.parametrize("tidy", [False, True])
def test_to_parquet_round_trip(
    price_api: list[float], entsoe: EntsoeClient, tmp_path: Path, *, tidy: bool
) -> None:
    """This function checks that the Parquet file reads back equal to the fetched frame."""
    path = entsoe.to_parquet(
        tmp_path / "p.parquet", "PT", "2020-01-01", "2020-01-02", tidy=tidy
    )
    expected = entsoe._frame("PT", "2020-01-01", "2020-01-02", tidy=tidy)
    pd.testing.assert_frame_equal(pd.read_parquet(path), expected)


def test_to_parquet_spliced(fake_api: list[dict[str, str]], tmp_path: Path) -> None:
    """This function checks that ``DE_SPLICED`` selects the spliced German series, honouring ``tz``."""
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
    """This function checks that a first run, an idempotent rerun, then a revision plus a new hour update the CSV."""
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
    """This function checks that a zero-byte or blank stored CSV counts as no existing data."""
    path = tmp_path / "pt.csv"
    path.write_bytes(blank)
    args = ("PT", "2020-01-01", "2020-01-02")
    assert len(entsoe.new_observations(path, *args)) == 3
    assert len(entsoe.update_csv(path, *args)) == 3
    assert list(pd.read_csv(path)["price"]) == [10.0, 20.0, 30.0]


def test_new_observations(
    price_api: list[float], entsoe: EntsoeClient, tmp_path: Path
) -> None:
    """This function checks that only missing (and optionally revised) rows come back."""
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
    """This function checks that a tidy CSV (string dates, string area) matches a fresh tidy pull."""
    path = tmp_path / "tidy.csv"
    args = ("PT", "2020-01-01", "2020-01-02")
    entsoe.update_csv(path, *args, tidy=True)
    assert entsoe.new_observations(path, *args, tidy=True).empty
    with pytest.raises(ValueError, match="other shape"):
        entsoe.new_observations(path, *args)


def test_update_csv_matches_offsets_in_local_time(
    price_api: list[float], entsoe: EntsoeClient, tmp_path: Path
) -> None:
    """This function checks that local-time CSV stamps (with offsets) round-trip to the same keys."""
    path = tmp_path / "local.csv"
    args = ("PT", "2020-01-01", "2020-01-02")
    entsoe.update_csv(path, *args, tz="Europe/Berlin")
    assert "+01:00" in path.read_text("utf-8")
    price_api.append(40.0)
    changed = entsoe.update_csv(path, *args, tz="Europe/Berlin")
    assert list(changed["price"]) == [40.0]
    assert len(pd.read_csv(path)) == 4


def test_update_csv_with_a_code_in_another_case(
    price_api: list[float], entsoe: EntsoeClient, tmp_path: Path
) -> None:
    """This function checks that the case of a code does not add every row a second time."""
    path = tmp_path / "fr.csv"
    args = ("2020-01-01", "2020-01-02")
    entsoe.update_csv(path, "10YFR-RTE------C", *args, tidy=True)
    before = path.read_bytes()
    assert entsoe.update_csv(path, "10yfr-rte------c", *args, tidy=True).empty
    assert path.read_bytes() == before


def test_file_with_a_lower_case_code_is_refused_until_repaired(
    price_api: list[float], entsoe: EntsoeClient, tmp_path: Path
) -> None:
    """This function checks a file written before the fix, then the repair that the changelog gives."""
    path = tmp_path / "fr.csv"
    args = ("10yfr-rte------c", "2020-01-01", "2020-01-02")
    entsoe.update_csv(path, *args, tidy=True)
    rows = path.read_text(encoding="utf-8").splitlines(keepends=True)
    lower = [row.replace("10YFR-RTE------C", args[0]) for row in rows[1:]]
    path.write_text("".join([*rows, *lower]), encoding="utf-8", newline="")
    before = path.read_bytes()
    with pytest.raises(ValueError, match=r"10yfr-rte------c.*10YFR-RTE------C"):
        entsoe.update_csv(path, *args, tidy=True)
    with pytest.raises(ValueError, match=r"10yfr-rte------c.*10YFR-RTE------C"):
        entsoe.new_observations(path, *args, tidy=True)
    assert path.read_bytes() == before

    table = pd.read_csv(path, dtype=str, keep_default_na=False)
    table["area"] = table["area"].str.upper()
    table = table.drop_duplicates(["date", "area"], keep="last")
    table = table.sort_values(["area", "date"])
    table.to_csv(path, index=False, lineterminator="\n")
    assert path.read_text(encoding="utf-8").splitlines(keepends=True) == rows
    assert entsoe.update_csv(path, *args, tidy=True).empty
    assert len(pd.read_csv(path)) == len(rows) - 1


@pytest.mark.parametrize("tidy", [False, True])
def test_made_up_file_with_intraday_quarter_hours_is_refused(
    api: responses.RequestsMock, entsoe: EntsoeClient, tmp_path: Path, *, tidy: bool
) -> None:
    """This function checks a file in which version 0.4.0 stored intraday prices beside hourly day-ahead ones."""
    day = ("2025-09-20T00:00Z", "2025-09-21T00:00Z")
    intraday = period(*day, "PT15M", [(1, 1.0)])
    answers = [
        document(time_series(intraday, contract="A01")),  # what 0.4.0 made of it
        document(
            time_series(period(*day, "PT60M", [(1, 100.0)]), contract="A01"),
            time_series(intraday, contract="A07", sequence=1),
        ),
    ]
    serve(api, lambda _query: (200, answers[0]))
    path = tmp_path / "es.csv"
    args = ("ES", "2025-09-20", "2025-09-21")
    stored = entsoe.update_csv(path, *args, tidy=tidy)
    before = path.read_bytes()
    answers.pop(0)
    message = "has prices within hours .* the first at 2025-09-20 00:15 UTC"
    with pytest.raises(ValueError, match=message):
        entsoe.update_csv(path, *args, tidy=tidy)
    for existing in (path, stored):
        with pytest.raises(ValueError, match=message):
            entsoe.new_observations(existing, *args, tidy=tidy)
    assert path.read_bytes() == before
    if tidy:  # another zone in the same file is not concerned
        assert len(entsoe.update_csv(path, "PT", *args[1:], tidy=True)) == 24


def test_update_csv_with_an_end_within_an_hour(
    api: responses.RequestsMock, entsoe: EntsoeClient, tmp_path: Path
) -> None:
    """This function checks that a second, shorter range of quarter hours keeps the stored rows after it."""
    day = ("2026-01-01T00:00Z", "2026-01-02T00:00Z")
    xml = document(time_series(period(*day, "PT15M", [(1, 1.0)]), contract="A01"))
    serve(api, lambda _query: (200, xml))
    path = tmp_path / "es.csv"
    entsoe.update_csv(path, "ES", "2026-01-01", "2026-01-02")
    before = path.read_bytes()
    assert entsoe.update_csv(path, "ES", "2026-01-01", "2026-01-01 10:15").empty
    assert path.read_bytes() == before


def test_update_csv_refuses_the_other_shape(
    price_api: list[float], entsoe: EntsoeClient, tmp_path: Path
) -> None:
    """This function checks that a default-shape update of a tidy CSV raises and leaves the file as it was."""
    path = tmp_path / "tidy.csv"
    args = ("PT", "2020-01-01", "2020-01-02")
    entsoe.update_csv(path, *args, tidy=True)
    written = path.read_bytes()
    with pytest.raises(SchemaChangeError, match="lack"):
        entsoe.update_csv(path, *args)
    assert path.read_bytes() == written
