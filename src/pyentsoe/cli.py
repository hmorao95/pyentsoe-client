"""
Command-line interface for :mod:`pyentsoe`, built with python-fire.

The ``pyentsoe`` console script and ``python -m pyentsoe`` both call
:func:`main`. The token is read only from the ``ENTSOE_API_TOKEN`` environment
variable, never from a command-line flag, so it does not land in shell history.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING

from pyentsoe.areas import AREAS
from pyentsoe.client import EntsoeClient
from pyentsoe.exceptions import EntsoeError

if TYPE_CHECKING:
    import pandas as pd


class _Cli:
    """
    Command-line facade over :class:`EntsoeClient`, exposed through python-fire.

    Each public method becomes a subcommand. Series are returned as text;
    ``--out`` writes them to a file instead and returns a status line. A bare
    output filename is written into ``outputs/``.
    """

    def __init__(self, cache_dir: str | None = None) -> None:
        """
        Initialise the facade; tests replace ``_client`` with a stubbed client.

        Args:
            cache_dir (str | None): Cache raw XML responses in this folder.
        """
        self._client = EntsoeClient(cache_dir=cache_dir)

    @staticmethod
    def _resolve_out(path: str) -> Path:
        """
        Route a bare filename into the ``outputs/`` folder.

        Args:
            path (str): The user-supplied destination path.

        Returns:
            Path: The resolved path to write to; its folder exists.
        """
        candidate = Path(path)
        if candidate.parent == Path():
            candidate = Path("outputs") / candidate
        candidate.parent.mkdir(parents=True, exist_ok=True)
        return candidate

    def _emit(self, prices: pd.Series, out: str | None) -> str:
        """
        Render a series as text, or write it to ``out``.

        Args:
            prices (pd.Series): The prices to show or save.
            out (str | None): Destination file; ``.json`` writes JSON (ISO
                dates), anything else CSV.

        Returns:
            str: The rendered series, or a status line when ``out`` is used.
        """
        if not out:
            return prices.to_string()
        path = self._resolve_out(out)
        if path.suffix.lower() == ".json":
            prices.to_json(path, date_format="iso")
        else:
            prices.to_csv(path)
        return f"Wrote {len(prices):,} rows -> {path}"

    @staticmethod
    def areas() -> str:
        """
        List the bidding zones known by name.

        Returns:
            str: One line per zone: name, EIC code, time zone and label.
        """
        width = max(len(name) for name in AREAS)
        return "\n".join(
            f"{name:<{width}}  {area.code}  {area.tz:<17}  {area.label}"
            for name, area in AREAS.items()
        )

    def day_ahead_prices(
        self,
        area: str,
        start: str,
        end: str,
        tz: str | None = None,
        out: str | None = None,
    ) -> str:
        """
        Fetch day-ahead prices (EUR/MWh) for one bidding zone over [start, end).

        Args:
            area (str): A zone name (see ``areas``) or an EIC code.
            start (str): Start date, e.g. ``2024-01-01`` (UTC).
            end (str): End date, exclusive.
            tz (str | None): Index time zone; ``local`` uses the zone's time.
            out (str | None): Write here instead of printing (CSV or ``.json``).

        Returns:
            str: The rendered series, or a status line when ``out`` is used.
        """
        prices = self._client.day_ahead_prices(area, str(start), str(end), tz=tz)
        return self._emit(prices, out)

    def day_ahead_prices_spliced(
        self, start: str, end: str, out: str | None = None
    ) -> str:
        """
        Fetch German day-ahead prices across the 2018 bidding-zone split.

        Args:
            start (str): Start date, e.g. ``2015-01-01`` (UTC).
            end (str): End date, exclusive.
            out (str | None): Write here instead of printing (CSV or ``.json``).

        Returns:
            str: The rendered series, or a status line when ``out`` is used.
        """
        prices = self._client.day_ahead_prices_spliced(str(start), str(end))
        return self._emit(prices, out)


def main() -> None:
    """
    Run the Fire-generated command-line interface.

    Raises:
        SystemExit: With code 1 after printing a concise message for an expected
            error (missing token, unknown area, empty range, HTTP failure).
    """
    import fire

    try:
        fire.Fire(_Cli, name="pyentsoe")
    except (EntsoeError, KeyError, ValueError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
