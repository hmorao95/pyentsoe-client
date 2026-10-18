"""Bidding-zone codes (EIC) for the ENTSO-E Transparency Platform.

Names follow the entsoe-py convention, so code written for that package carries over.
The list covers the euro area plus the zones a euro-area study needs for splicing.
"""

from __future__ import annotations

from typing import NamedTuple


class Area(NamedTuple):
    code: str
    tz: str
    label: str


AREAS: dict[str, Area] = {
    "DE_LU": Area("10Y1001A1001A82H", "Europe/Berlin", "Germany-Luxembourg (from 2018-10-01)"),
    "DE_AT_LU": Area(
        "10Y1001A1001A63L", "Europe/Berlin", "Germany-Austria-Luxembourg (to 2018-09-30)"
    ),
    "AT": Area("10YAT-APG------L", "Europe/Vienna", "Austria"),
    "BE": Area("10YBE----------2", "Europe/Brussels", "Belgium"),
    "BG": Area("10YCA-BULGARIA-R", "Europe/Sofia", "Bulgaria"),
    "EE": Area("10Y1001A1001A39I", "Europe/Tallinn", "Estonia"),
    "ES": Area("10YES-REE------0", "Europe/Madrid", "Spain"),
    "FI": Area("10YFI-1--------U", "Europe/Helsinki", "Finland"),
    "FR": Area("10YFR-RTE------C", "Europe/Paris", "France"),
    "GR": Area("10YGR-HTSO-----Y", "Europe/Athens", "Greece"),
    "HR": Area("10YHR-HEP------M", "Europe/Zagreb", "Croatia"),
    "IE_SEM": Area("10Y1001A1001A59C", "Europe/Dublin", "Ireland (single electricity market)"),
    "IT_NORD": Area("10Y1001A1001A73I", "Europe/Rome", "Italy North"),
    "IT_CNOR": Area("10Y1001A1001A70O", "Europe/Rome", "Italy Centre-North"),
    "IT_CSUD": Area("10Y1001A1001A71M", "Europe/Rome", "Italy Centre-South"),
    "IT_SUD": Area("10Y1001A1001A788", "Europe/Rome", "Italy South"),
    "IT_SICI": Area("10Y1001A1001A75E", "Europe/Rome", "Italy Sicily"),
    "IT_SARD": Area("10Y1001A1001A74G", "Europe/Rome", "Italy Sardinia"),
    "IT_CALA": Area("10Y1001C--00096J", "Europe/Rome", "Italy Calabria"),
    "LT": Area("10YLT-1001A0008Q", "Europe/Vilnius", "Lithuania"),
    "LV": Area("10YLV-1001A00074", "Europe/Riga", "Latvia"),
    "NL": Area("10YNL----------L", "Europe/Amsterdam", "Netherlands"),
    "PT": Area("10YPT-REN------W", "Europe/Lisbon", "Portugal"),
    "SI": Area("10YSI-ELES-----O", "Europe/Ljubljana", "Slovenia"),
    "SK": Area("10YSK-SEPS-----K", "Europe/Bratislava", "Slovakia"),
}

# Germany changed bidding zone on 2018-10-01 (UTC 2018-09-30 22:00): the old DE-AT-LU
# zone split into DE-LU and AT. `day_ahead_prices_spliced` uses this date.
DE_LU_SPLIT = "2018-09-30T22:00Z"


def lookup(area: str) -> Area:
    """Return the :class:`Area` for a name such as ``"FR"`` or a raw EIC code."""
    if area in AREAS:
        return AREAS[area]
    for item in AREAS.values():
        if item.code == area:
            return item
    if len(area) == 16:  # an EIC code we do not list; accept it as is
        return Area(area, "UTC", area)
    known = ", ".join(sorted(AREAS))
    raise KeyError(f"Unknown area {area!r}. Known names: {known}")
