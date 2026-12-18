"""Shared pytest fixtures: the network mock, fake APIs, CLI facade and logger cleanup."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pandas as pd
import pytest
import responses

from fakes import (
    ACK_999,
    FAKE_TOKEN,
    day_document,
    document,
    period,
    serve,
    time_series,
)
from pyentsoe import (
    EntsoeClient,
    cli,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from fakes import (
        Outcome,
    )


# wrapkit's fixtures: fresh throttles and recorded (not slept) sleeps.
pytest_plugins = ["wrapkit.testing"]


@pytest.fixture(autouse=True)
def no_sleep(wrapkit_fresh_throttles: None, wrapkit_sleeps: list[float]) -> None:
    """Make retries and throttling instant, each test with a fresh throttle history.

    wrapkit's retry and throttle sleeps are recorded in ``wrapkit_sleeps``
    instead of slept; ask for that fixture to assert the waits.
    """


@pytest.fixture(autouse=True)
def api() -> Iterator[responses.RequestsMock]:
    """Intercept every ``requests`` call; an unregistered URL raises, never leaves."""
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        yield mock


@pytest.fixture
def fake_api(api: responses.RequestsMock) -> list[dict[str, str]]:
    """Serve one hourly day per request, keyed on periodStart; record queries."""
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
    """A CLI facade whose client talks to the fake API, writing under tmp_path."""
    monkeypatch.setenv("ENTSOE_API_TOKEN", FAKE_TOKEN)
    monkeypatch.chdir(tmp_path)
    return cli._Cli()


# -- logging ---------------------------------------------------------------
@pytest.fixture(autouse=True)
def _reset_package_logger() -> Iterator[None]:
    """Undo any CLI logging setup a test made, so tests stay independent."""
    yield
    log = logging.getLogger("pyentsoe")
    for handler in list(log.handlers):
        if getattr(handler, cli._CLI_HANDLER_FLAG, False):
            log.removeHandler(handler)
            handler.close()
    log.setLevel(logging.NOTSET)


@pytest.fixture
def price_api(api: responses.RequestsMock) -> list[float]:
    """Serve hourly prices from 2020-01-01T00:00Z taken from a mutable list."""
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
def entsoe(monkeypatch: pytest.MonkeyPatch) -> EntsoeClient:
    """A client with a dummy token."""
    monkeypatch.setenv("ENTSOE_API_TOKEN", FAKE_TOKEN)
    return EntsoeClient()
