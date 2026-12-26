"""This module parses ENTSO-E XML market documents into pandas objects."""

from __future__ import annotations  # For postponed evaluation of annotations

import operator  # For sorting the pieces by start
import re  # For the resolution pattern
import warnings  # For telling the caller about other currencies and missing days
import xml.etree.ElementTree as ET  # For parsing the XML  # ruff: ignore[suspicious-xml-etree-import] - safe for this input; see parse_xml
from pathlib import Path  # For the package's folder, skipped in warnings

import pandas as pd  # For the price series and time steps

from pyentsoe.exceptions import (
    EntsoeError,  # For malformed or refused documents
    NoMatchingDataError,  # For acknowledgements meaning no data
)

_RESOLUTION = re.compile(r"^PT(\d+)([MH])$")

#: The currency most zones publish in; also assumed for a series naming none.
_EURO = "EUR"

#: The service's text for an empty answer, in lower case. Its reason code, 999,
#: also comes with refusals and during outages, so the text decides.
_NO_DATA = "no matching data"

#: The ``contract_MarketAgreement.type`` of a day-ahead auction. The same document
#: also lists the intraday auctions of some zones, with the type ``A07``.
_DAY_AHEAD = "A01"

# Warnings are reported at the caller's line, not inside the package.
_PACKAGE_DIR = str(Path(__file__).parent)


def _local(tag: str) -> str:
    """
    This function drops the XML namespace from a tag.

    Args:
        tag (str): A tag such as ``{urn:...}Period``.

    Returns:
        str: The local name, such as ``Period``.
    """
    return tag.rsplit("}", 1)[-1]


def _child(node: ET.Element, name: str) -> ET.Element | None:
    """
    This function returns the first direct child with a given local name.

    Args:
        node (ET.Element): The parent element.
        name (str): The local (namespace-free) tag name.

    Returns:
        ET.Element | None: The child, or ``None`` if there is none.
    """
    for item in node:
        if _local(item.tag) == name:
            return item
    return None


def _children(node: ET.Element, name: str) -> list[ET.Element]:
    """
    This function returns every direct child with a given local name.

    Args:
        node (ET.Element): The parent element.
        name (str): The local (namespace-free) tag name.

    Returns:
        list[ET.Element]: The matching children, in document order.
    """
    return [item for item in node if _local(item.tag) == name]


def _text(node: ET.Element, path: str) -> str | None:
    """
    This function returns the text at a slash-separated path of local names.

    Args:
        node (ET.Element): The element to start from.
        path (str): Local names separated by ``/``, such as ``timeInterval/start``.

    Returns:
        str | None: The text, or ``None`` if any step of the path is missing.
    """
    current: ET.Element | None = node
    for name in path.split("/"):
        if current is None:
            return None
        current = _child(current, name)
    return None if current is None else current.text


def resolution_to_offset(resolution: str) -> pd.Timedelta:
    """
    This function turns an ISO 8601 duration such as ``PT15M`` or ``PT60M`` into a Timedelta.

    Args:
        resolution (str): The ``<resolution>`` text of a ``<Period>``.

    Returns:
        pd.Timedelta: The step between two points.

    Raises:
        EntsoeError: If the duration is not in minutes or hours.
    """
    match = _RESOLUTION.match(resolution)
    if not match:
        msg = f"Unsupported resolution {resolution!r}"
        raise EntsoeError(msg)
    size, unit = int(match.group(1)), match.group(2)
    return pd.Timedelta(minutes=size) if unit == "M" else pd.Timedelta(hours=size)


def check_acknowledgement(root: ET.Element) -> None:
    """
    This function raises if the document is an acknowledgement (the API's error format).

    The reason code of an empty answer, 999, is also that of refusals (too many
    time series, too long a period) and of outages. Only the text tells them
    apart, so 999 with any other text, or with none, is an error.

    Args:
        root (ET.Element): The root element of a response document.

    Raises:
        NoMatchingDataError: If the reason code is 999 and the text says "no
            matching data".
        EntsoeError: For any other acknowledgement, with the service's text.
    """
    if _local(root.tag) != "Acknowledgement_MarketDocument":
        return
    reason = _child(root, "Reason")
    code = None if reason is None else _text(reason, "code")
    text = " ".join(("" if reason is None else _text(reason, "text") or "").split())
    if code == "999" and _NO_DATA in text.lower():
        raise NoMatchingDataError(text)
    msg = f"ENTSO-E refused the request (reason {code}): {text or 'no text given'}"
    raise EntsoeError(msg)


def raise_for_acknowledgement(body: bytes) -> None:
    """
    This function raises the acknowledgement's error if an HTTP error body carries one.

    Bad queries and empty results come back as HTTP 400 with an acknowledgement
    document; a body that is not XML is ignored.

    Args:
        body (bytes): The error response body.
    """
    try:
        root = parse_xml(body)
    except ET.ParseError:
        return
    check_acknowledgement(root)


def _span(period: ET.Element) -> tuple[pd.Timestamp, pd.Timestamp]:
    """
    This function returns the start and the end of a ``<Period>``.

    Args:
        period (ET.Element): A ``<Period>`` element.

    Returns:
        tuple[pd.Timestamp, pd.Timestamp]: The start and the exclusive end.

    Raises:
        EntsoeError: If the period has no time interval.
    """
    start = _text(period, "timeInterval/start")
    end = _text(period, "timeInterval/end")
    if start is None or end is None:
        msg = "A <Period> has no time interval."
        raise EntsoeError(msg)
    return pd.Timestamp(start), pd.Timestamp(end)


def _period_series(period: ET.Element) -> pd.Series:
    """
    This function returns one ``<Period>`` as a price series on its full regular grid.

    Curve type A03 (used for day-ahead prices since 2023) omits a point when its
    value equals the previous one, so missing positions are filled forward.

    Args:
        period (ET.Element): A ``<Period>`` element.

    Returns:
        pd.Series: Prices indexed by UTC timestamps.
    """
    start, end = _span(period)
    step = resolution_to_offset(_text(period, "resolution") or "")
    n_steps = int((end - start) / step)
    positions: list[int] = []
    prices: list[float] = []
    for point in _children(period, "Point"):
        position = _text(point, "position")
        price = _text(point, "price.amount")
        if position is None or price is None:
            continue
        positions.append(int(position))
        prices.append(float(price))
    by_position = pd.Series(prices, index=positions, dtype="float64")
    by_position = by_position[~by_position.index.duplicated(keep="first")]
    full = by_position.reindex(range(1, n_steps + 1)).ffill()
    index = pd.date_range(start, periods=n_steps, freq=step, tz="UTC")
    return pd.Series(full.to_numpy(), index=index, name="price")


def parse_xml(xml_text: str | bytes) -> ET.Element:
    """
    This function parses an API response into an element tree.

    The response comes from the ENTSO-E API over HTTPS. The standard-library
    parser (expat >= 2.4.1, bundled with every supported Python) never resolves
    external entities and caps entity expansion, which covers the attacks
    ``defusedxml`` guards against.

    Args:
        xml_text (str | bytes): The XML document.

    Returns:
        ET.Element: The root element.
    """
    return ET.fromstring(xml_text)  # ruff: ignore[suspicious-xml-element-tree-usage] - see docstring


def _warn_intraday_only(
    intraday: list[tuple[pd.Timestamp, pd.Timestamp]],
    times: pd.DatetimeIndex,
    area: str | None,
) -> None:
    """
    This function warns about the days for which the answer has intraday prices only.

    Args:
        intraday (list[tuple[pd.Timestamp, pd.Timestamp]]): The start and the
            exclusive end of every intraday auction's period.
        times (pd.DatetimeIndex): The times of the day-ahead prices, sorted.
        area (str | None): The zone, for the message.
    """
    gaps: list[tuple[pd.Timestamp, pd.Timestamp]] = []
    for start, end in sorted(intraday):
        if times.searchsorted(start) < times.searchsorted(end):
            continue  # there is a day-ahead price
        if gaps and start <= gaps[-1][1]:
            gaps[-1] = (gaps[-1][0], max(gaps[-1][1], end))
        else:
            gaps.append((start, end))
    if gaps:
        form = "%Y-%m-%d %H:%M"
        named = ", ".join(f"{a.strftime(form)} to {b.strftime(form)}" for a, b in gaps)
        msg = (
            f"No day-ahead prices{f' for {area}' if area else ''} from {named} UTC. "
            "The answer has intraday auction prices there; they are not returned."
        )
        warnings.warn(msg, UserWarning, skip_file_prefixes=(_PACKAGE_DIR,))


def parse_price_table(xml_text: str | bytes, area: str | None = None) -> pd.DataFrame:
    """
    This function parses a day-ahead price document (A44) into prices with their currency.

    Each ``<TimeSeries>`` names its currency in ``currency_Unit.name``; some
    zones published in their own currency in some years. A series that names
    none counts as euros. Prices are never converted.

    Each series also names its contract type. Some zones list their intraday
    auctions in the same document: those are left out, whatever their order and
    resolution. A series that names no contract type is kept. For days that have
    intraday prices only, nothing is returned and a ``UserWarning`` names them.

    When the document carries several classification sequences for the same
    hours (some zones publish more than one auction result), only sequence 1 is
    kept. When series of different resolutions cover the same time, the finest
    one supplies the price at a shared timestamp: a 15-minute series' ``:00``
    point is that quarter hour's price, not the hourly one.

    Args:
        xml_text (str | bytes): The XML document.
        area (str | None): The zone, named in the warning.

    Returns:
        pd.DataFrame: The columns ``price`` and ``currency`` (a code such as
        ``EUR``), indexed by UTC ``time``.

    Raises:
        NoMatchingDataError: If the document holds no day-ahead price points.
    """
    root = parse_xml(xml_text)
    check_acknowledgement(root)
    pieces: list[tuple[pd.Timedelta, pd.DataFrame]] = []
    intraday: list[tuple[pd.Timestamp, pd.Timestamp]] = []
    for series in _children(root, "TimeSeries"):
        contract = (_text(series, "contract_MarketAgreement.type") or "").strip()
        if contract not in {"", _DAY_AHEAD}:
            intraday.extend(_span(period) for period in _children(series, "Period"))
            continue
        sequence = _text(
            series, "classificationSequence_AttributeInstanceComponent.position"
        )
        if sequence not in {None, "1"}:
            continue
        currency = (_text(series, "currency_Unit.name") or "").strip() or _EURO
        pieces.extend(
            (
                resolution_to_offset(_text(period, "resolution") or ""),
                _period_series(period).to_frame().assign(currency=currency),
            )
            for period in _children(series, "Period")
        )
    if not pieces:
        _warn_intraday_only(intraday, pd.DatetimeIndex([], tz="UTC"), area)
        msg = "The document holds no day-ahead price points."
        raise NoMatchingDataError(msg)
    # Finest resolution first (the sort is stable, so document order breaks
    # ties); dropping duplicates before sorting by time keeps that order.
    pieces.sort(key=operator.itemgetter(0))
    table: pd.DataFrame = pd.concat([piece for _, piece in pieces])
    table = table[~table.index.duplicated(keep="first")].sort_index()
    table.index.name = "time"
    _warn_intraday_only(intraday, pd.DatetimeIndex(table.index), area)
    return table


def plain_prices(table: pd.DataFrame) -> pd.Series:
    """
    This function drops the currency of a price table, with a warning if it is not all euros.

    The plain series has no room for a unit, so the warning is the only sign
    that its numbers are in another currency.

    Args:
        table (pd.DataFrame): The columns ``price`` and ``currency``; the zone,
            if known, is in ``attrs["area"]``.

    Returns:
        pd.Series: The ``price`` column, unconverted.
    """
    currencies = sorted(set(table["currency"]))
    if currencies not in ([], [_EURO]):
        area = table.attrs.get("area")
        msg = (
            f"Day-ahead prices{f' for {area}' if area else ''} are in "
            f"{' and '.join(currencies)}, not only {_EURO}. They are not "
            "converted; tidy=True gives the unit of each row."
        )
        warnings.warn(msg, UserWarning, skip_file_prefixes=(_PACKAGE_DIR,))
    return table["price"]


def parse_prices(xml_text: str | bytes) -> pd.Series:
    """
    This function parses a day-ahead price document (A44) into a UTC-indexed series.

    Prices are per MWh in the document's currency: EUR for most zones. If it
    is another one, a ``UserWarning`` names it; prices are never converted.
    See :func:`parse_price_table` for how overlapping series are resolved.

    Args:
        xml_text (str | bytes): The XML document.

    Returns:
        pd.Series: Prices named ``price``, indexed by UTC ``time``.
    """
    return plain_prices(parse_price_table(xml_text))
