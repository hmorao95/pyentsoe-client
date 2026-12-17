"""
Canned ENTSO-E answers for the offline tests.

The XML documents are synthetic: built here in the layout of the Transparency
Platform's publication and acknowledgement documents, with made-up prices.
:func:`serve` answers every GET of the API through the autouse ``responses``
mock in ``conftest.py``, so every code path down to the session runs for real
and no test ever calls the API.
"""

from __future__ import annotations

import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pandas as pd
import responses

from pyentsoe import client as client_module

if TYPE_CHECKING:
    from collections.abc import Callable

    import requests


#: A canned answer: an HTTP status and body, or an exception to raise.
Outcome = tuple[int, bytes] | Exception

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


def query_of(request: requests.PreparedRequest) -> dict[str, str]:
    """Return a request's query parameters as a dict."""
    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(str(request.url)).query))


def request_kwargs(call: responses.Call) -> dict[str, Any]:
    """Return the keyword arguments ``requests`` passed to the adapter."""
    kwargs: dict[str, Any] = vars(call.request)["req_kwargs"]
    return kwargs


def serve(
    api: responses.RequestsMock, handler: Callable[[dict[str, str]], Outcome]
) -> None:
    """Answer every GET of the API with ``handler(query)``, re-registering."""

    def callback(
        request: requests.PreparedRequest,
    ) -> tuple[int, dict[str, str], bytes]:
        outcome = handler(query_of(request))
        if isinstance(outcome, Exception):
            raise outcome
        status, body = outcome
        return status, {}, body

    api.reset()
    api.add_callback(responses.GET, client_module.DEFAULT_BASE_URL, callback=callback)


def failing(api: responses.RequestsMock, *outcomes: Outcome) -> None:
    """Answer with ``outcomes`` in turn (statuses or exceptions), then succeed."""
    queue = list(outcomes)

    def handler(_query: dict[str, str]) -> Outcome:
        if queue:
            return queue.pop(0)
        return 200, day_document(pd.Timestamp("2020-01-01", tz="UTC"))

    serve(api, handler)
