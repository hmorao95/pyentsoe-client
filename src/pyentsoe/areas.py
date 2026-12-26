"""
This module lists the bidding-zone codes (EIC) for the ENTSO-E Transparency Platform.

Names follow the entsoe-py convention, so code written for that package carries
over. The list covers the euro area plus the zones a euro-area study needs for
splicing.
"""

from __future__ import annotations  # For postponed evaluation of annotations

from typing import NamedTuple  # For the Area record

#: Length of an Energy Identification Code (EIC), such as ``10YFR-RTE------C``.
EIC_LENGTH = 16


class Area(NamedTuple):
    """
    This class is one bidding zone.

    Attributes:
        code (str): The zone's 16-character EIC code, used in API queries.
        tz (str): The zone's IANA time zone, used for ``tz="local"``.
        label (str): A human-readable name.
    """

    code: str
    tz: str
    label: str


AREAS: dict[str, Area] = {
    "DE_LU": Area(
        "10Y1001A1001A82H", "Europe/Berlin", "Germany-Luxembourg (from 2018-10-01)"
    ),
    "DE_AT_LU": Area(
        "10Y1001A1001A63L",
        "Europe/Berlin",
        "Germany-Austria-Luxembourg (to 2018-09-30)",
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
    "IE_SEM": Area(
        "10Y1001A1001A59C", "Europe/Dublin", "Ireland (single electricity market)"
    ),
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
    """
    This function returns the :class:`Area` for a name such as ``"FR"`` or a raw EIC code.

    Names and codes match in any case (``"de_lu"`` is ``"DE_LU"``). A
    16-character EIC code that is not in :data:`AREAS` is accepted too, in upper
    case and with UTC as its time zone.

    Args:
        area (str): A zone name from :data:`AREAS` or an EIC code.

    Returns:
        Area: The matching bidding zone.

    Raises:
        KeyError: If ``area`` is neither a known name nor an EIC code.
    """
    code = area.upper()
    if code in AREAS:
        return AREAS[code]
    for item in AREAS.values():
        if item.code == code:
            return item
    if len(code) == EIC_LENGTH:  # an EIC code we do not list; accept it
        return Area(code, "UTC", code)
    known = ", ".join(sorted(AREAS))
    msg = f"Unknown area {area!r}. Known names: {known}"
    raise KeyError(msg)
