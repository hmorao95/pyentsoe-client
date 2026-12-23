"""This module provides shared pytest fixtures: the network mock, fake APIs, CLI facade and logger cleanup."""

from __future__ import annotations  # For postponed evaluation of annotations

import logging  # For resetting the package logger
from typing import TYPE_CHECKING  # For imports needed only by the type checker

import pandas as pd  # For the requested period starts
import pytest  # For the fixtures
import responses  # For mocking the HTTP layer

from fakes import (
    ACK_999,  # For the no-data acknowledgement
    FAKE_TOKEN,  # For the dummy token
    day_document,  # For a one-day price document
    document,  # For wrapping time series in a document
    period,  # For building a period
    serve,  # For answering the API's GETs
    time_series,  # For building a time series
)
from pyentsoe import (
    EntsoeClient,  # For the client the fixtures build
    cli,  # For the CLI facade
)

if TYPE_CHECKING:
    from collections.abc import Iterator  # For the generator fixtures' type
    from pathlib import Path  # For the temporary output folder

    from fakes import (
        Outcome,  # For the handler's return type
    )


# wrapkit's fixtures: fresh throttles and recorded (not slept) sleeps.
pytest_plugins = ["wrapkit.testing"]


@pytest.fixture(autouse=True)
def no_sleep(wrapkit_fresh_throttles: None, wrapkit_sleeps: list[float]) -> None:
    """
    This function makes retries and throttling instant, each test with a fresh throttle history.

    wrapkit's retry and throttle sleeps are recorded in ``wrapkit_sleeps``
    instead of slept; ask for that fixture to assert the waits.
    """


@pytest.fixture(autouse=True)
def api() -> Iterator[responses.RequestsMock]:
    """This function intercepts every ``requests`` call; an unregistered URL raises and never leaves."""
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        yield mock


@pytest.fixture
def fake_api(api: responses.RequestsMock) -> list[dict[str, str]]:
    """This function serves one hourly day per request, keyed on periodStart, and records the queries."""
    calls: list[dict[str, str]] = []

    def handler(query: dict[str, str]) -> Outcome:
        calls.append(query)
        start = pd.Timestamp(query["periodStart"], tz="UTC")
        if start.year == 2016:
            return 400, ACK_999
        return 200, day_document(start)

    serve(api, handler)
    return calls


# -- command line ----------------------------------------------------------
@pytest.fixture
def cli_facade(
    monkeypatch: pytest.MonkeyPatch,
    fake_api: list[dict[str, str]],
    tmp_path: Path,
) -> cli._Cli:
    """This function returns a CLI facade whose client talks to the fake API, writing under tmp_path."""
    monkeypatch.setenv("ENTSOE_API_TOKEN", FAKE_TOKEN)
    monkeypatch.chdir(tmp_path)
    return cli._Cli()


# -- logging ---------------------------------------------------------------
@pytest.fixture(autouse=True)
def _reset_package_logger() -> Iterator[None]:
    """This function undoes any CLI logging setup a test made, so tests stay independent."""
    yield
    log = logging.getLogger("pyentsoe")
    for handler in list(log.handlers):
        if getattr(handler, cli._CLI_HANDLER_FLAG, False):
            log.removeHandler(handler)
            handler.close()
    log.setLevel(logging.NOTSET)


@pytest.fixture
def price_api(api: responses.RequestsMock) -> list[float]:
    """This function serves hourly prices from 2020-01-01T00:00Z taken from a mutable list."""
    values: list[float] = [10.0, 20.0, 30.0]

    def handler(_query: dict[str, str]) -> Outcome:
        start = pd.Timestamp("2020-01-01T00:00Z")
        end = start + pd.Timedelta(hours=len(values))
        points = list(enumerate(values, start=1))
        xml = document(
            time_series(
                period(
                    start.strftime("%Y-%m-%dT%H:%MZ"),
                    end.strftime("%Y-%m-%dT%H:%MZ"),
                    "PT60M",
                    points,
                )
            )
        )
        return 200, xml

    serve(api, handler)
    return values


@pytest.fixture
def leva_api(api: responses.RequestsMock) -> None:
    """This function serves two hours a year at 100.0: in BGN before 2026, in EUR from then on."""

    def handler(query: dict[str, str]) -> Outcome:
        start = pd.Timestamp(query["periodStart"], tz="UTC")
        stamps = [start + pd.Timedelta(hours=h) for h in (0, 2)]
        lo, hi = (stamp.strftime("%Y-%m-%dT%H:%MZ") for stamp in stamps)
        currency = "BGN" if start.year < 2026 else "EUR"
        points = period(lo, hi, "PT60M", [(1, 100.0)])
        return 200, document(time_series(points, currency=currency))

    serve(api, handler)


@pytest.fixture
def entsoe(monkeypatch: pytest.MonkeyPatch) -> EntsoeClient:
    """This function returns a client with a dummy token."""
    monkeypatch.setenv("ENTSOE_API_TOKEN", FAKE_TOKEN)
    return EntsoeClient()
