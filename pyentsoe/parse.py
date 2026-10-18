"""Parse ENTSO-E XML market documents into pandas objects."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

import pandas as pd

from .exceptions import EntsoeError, NoMatchingDataError

_RESOLUTION = re.compile(r"^PT(\d+)([MH])$")


def _local(tag: str) -> str:
    """Drop the XML namespace from a tag."""
    return tag.rsplit("}", 1)[-1]


def _child(node: ET.Element, name: str) -> ET.Element | None:
    for item in node:
        if _local(item.tag) == name:
            return item
    return None


def _children(node: ET.Element, name: str) -> list[ET.Element]:
    return [item for item in node if _local(item.tag) == name]


def _text(node: ET.Element, path: str) -> str | None:
    """Text at a slash-separated path of local names, or None."""
    current: ET.Element | None = node
    for name in path.split("/"):
        if current is None:
            return None
        current = _child(current, name)
    return None if current is None else current.text


def resolution_to_offset(resolution: str) -> pd.Timedelta:
    """Turn an ISO 8601 duration such as ``PT15M`` or ``PT60M`` into a Timedelta."""
    match = _RESOLUTION.match(resolution)
    if not match:
        raise EntsoeError(f"Unsupported resolution {resolution!r}")
    size, unit = int(match.group(1)), match.group(2)
    return pd.Timedelta(minutes=size) if unit == "M" else pd.Timedelta(hours=size)


def check_acknowledgement(root: ET.Element) -> None:
    """Raise if the document is an acknowledgement (the API's error format)."""
    if _local(root.tag) != "Acknowledgement_MarketDocument":
        return
    reason = _child(root, "Reason")
    code = None if reason is None else _text(reason, "code")
    text = None if reason is None else _text(reason, "text")
    if code == "999":
        raise NoMatchingDataError(text or "No matching data found.")
    raise EntsoeError(f"ENTSO-E refused the request (reason {code}): {text}")


def _period_series(period: ET.Element) -> pd.Series:
    """One <Period> as a price series on its full regular grid.

    Curve type A03 (used for day-ahead prices since 2023) omits a point when its value
    equals the previous one, so missing positions are filled forward.
    """
    start_text = _text(period, "timeInterval/start")
    end_text = _text(period, "timeInterval/end")
    if start_text is None or end_text is None:
        raise EntsoeError("A <Period> has no time interval.")
    start, end = pd.Timestamp(start_text), pd.Timestamp(end_text)
    step = resolution_to_offset(_text(period, "resolution") or "")
    n_steps = int((end - start) / step)
    positions, prices = [], []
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


def parse_prices(xml_text: str | bytes) -> pd.Series:
    """Parse a day-ahead price document (A44) into a UTC-indexed series in EUR/MWh.

    When the document carries several classification sequences for the same hours
    (some zones publish more than one auction result), only sequence 1 is kept.
    """
    root = ET.fromstring(xml_text)
    check_acknowledgement(root)
    pieces = []
    for series in _children(root, "TimeSeries"):
        sequence = _text(series, "classificationSequence_AttributeInstanceComponent.position")
        if sequence not in (None, "1"):
            continue
        for period in _children(series, "Period"):
            pieces.append(_period_series(period))
    if not pieces:
        raise NoMatchingDataError("The document holds no price points.")
    prices = pd.concat(pieces).sort_index()
    prices = prices[~prices.index.duplicated(keep="first")]
    prices.index.name = "time"
    return prices
