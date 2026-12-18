"""This module tests :mod:`pyentsoe.areas`."""

from __future__ import annotations  # For postponed evaluation of annotations

import pytest  # For raises checks

from fakes import (
    FAKE_TOKEN,  # For the dummy token
)
from pyentsoe import (
    EntsoeClient,  # For the client under test
    lookup,  # For the zone lookup under test
)


# -- areas and chunks ----------------------------------------------------------
def test_lookup_by_name_and_code() -> None:
    """This function checks that areas resolve by name, listed code and unlisted EIC code."""
    assert lookup("PT").code == "10YPT-REN------W"
    assert lookup("10YPT-REN------W").tz == "Europe/Lisbon"
    assert lookup("10Y1001A1001A00X").tz == "UTC"
    with pytest.raises(KeyError):
        lookup("XX")


def test_lookup_ignores_case(fake_api: list[dict[str, str]]) -> None:
    """This function checks that ``de_lu`` is ``DE_LU``, and the tidy ``area`` key is spelt canonically."""
    assert lookup("de_lu") == lookup("DE_LU")
    assert lookup("10yfr-rte------c") == lookup("FR")
    frame = EntsoeClient(FAKE_TOKEN, throttle=0).day_ahead_prices(
        "fr", "2020-01-01", "2020-01-02", tidy=True
    )
    assert set(frame["area"]) == {"FR"}
