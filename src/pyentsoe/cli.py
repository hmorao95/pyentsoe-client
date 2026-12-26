"""
This module provides the command-line interface for :mod:`pyentsoe`, built with python-fire.

The ``pyentsoe`` console script and ``python -m pyentsoe`` both call
:func:`cli`, which runs :func:`main`. The token is read only from the
``ENTSOE_API_TOKEN`` environment variable, never from a command-line flag, so
it does not land in shell history.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import io  # For spotting text streams to reconfigure
import sys  # For the standard streams
from functools import partial  # For the writer of each output format
from pathlib import Path  # For the output and log file paths
from typing import TYPE_CHECKING  # For imports needed only by the type checker

import pandas as pd  # For the price series and frames shown
from wrapkit.cli import (
    resolve_out,  # For bare output names
    run,  # For running the CLI
    set_parse_fns,  # For keeping zones and dates as typed
)
from wrapkit.log import (
    LOG_LEVELS,  # For the accepted log level names
    PlainFormatter,  # For the colourless log file formatter
    configure_logging,  # For attaching the console and file handlers
    package_logger,  # For the package's logger
)

from pyentsoe._frames import (
    check_writable,  # For refusing an output file before a download
    replace_file,  # For writing an output file in one step
)
from pyentsoe.areas import AREAS  # For listing the known zones
from pyentsoe.client import EntsoeClient  # For the client the commands use
from pyentsoe.exceptions import EntsoeError  # For the errors reported as one line

if TYPE_CHECKING:
    from collections.abc import Callable  # For the writer's type

_log = package_logger("pyentsoe")

# Levels accepted by the CLI's ``--log-level`` flag.
_LOG_LEVELS = LOG_LEVELS

# Marks the handlers the CLI installs, so reconfiguring replaces them instead of
# stacking duplicates.
_CLI_HANDLER_FLAG = "_pyentsoe_cli_handler"

# File formatter that renders tracebacks without color.
_PlainFormatter = PlainFormatter


def _configure_logging(
    level: str = "WARNING", log_file: str | Path | None = None
) -> None:
    """
    This function attaches the CLI's console (and optional file) handlers to the package logger.

    Only the command line calls this; the library itself never configures
    logging. The console handler writes colored records to stderr, so stdout
    keeps only the command's output and can still be piped. The file handler,
    when requested, appends every record down to DEBUG with full timestamps,
    whatever the console level. Calling it again replaces the handlers it added
    earlier rather than stacking duplicates.

    Args:
        level (str): Console threshold, one of ``DEBUG``, ``INFO``, ``WARNING``
            or ``ERROR`` (case-insensitive).
        log_file (str | Path | None): Path of a log file to append to, or
            ``None`` for console logging only.

    Note:
        ``level`` must be ``DEBUG``, ``INFO``, ``WARNING`` or ``ERROR``;
        anything else raises ``ValueError``.
    """
    configure_logging(
        _log,
        str(level),
        str(log_file) if log_file else None,
        flag=_CLI_HANDLER_FLAG,
    )


class _Cli:
    """
    This class is the command-line facade over :class:`EntsoeClient`, exposed through python-fire.

    Each public method becomes a subcommand. Series are returned as text;
    ``--out`` writes them to a file instead and returns a status line. A bare
    output filename is written into ``outputs/``.

    The constructor's parameters become global flags, accepted with any
    command: ``--log-level`` and ``--log-file``.
    """

    def __init__(
        self,
        log_level: str = "WARNING",
        log_file: str | None = None,
    ) -> None:
        """
        This method sets up CLI logging and the client; tests replace ``_client`` with a stub.

        Args:
            log_level (str): Console log threshold: ``DEBUG``, ``INFO``,
                ``WARNING`` (default, quiet) or ``ERROR``. Log lines go to
                stderr, so command output on stdout stays clean.
            log_file (str | None): Append a full DEBUG log with timestamps to
                this file. A bare filename is written into ``outputs/``.
        """
        _configure_logging(log_level, self._resolve_out(log_file) if log_file else None)
        self._client = EntsoeClient()

    @staticmethod
    def _resolve_out(path: str) -> Path:
        """
        This method routes a bare filename into the ``outputs/`` folder.

        Args:
            path (str): The user-supplied destination path.

        Returns:
            Path: The resolved path to write to; its folder exists.
        """
        candidate = Path(resolve_out(path))
        candidate.parent.mkdir(parents=True, exist_ok=True)
        return candidate

    def _emit(self, prices: pd.Series | pd.DataFrame, out: str | None) -> str:
        """
        This method renders prices as text, or writes them to ``out``.

        Args:
            prices (pd.Series | pd.DataFrame): The prices to show or save: a
                series (default shape) or the tidy DataFrame.
            out (str | None): Destination file; ``.json`` writes JSON (ISO
                dates), ``.parquet`` Parquet, anything else CSV.

        Returns:
            str: The rendered prices, or a status line when ``out`` is used.
        """
        tidy = isinstance(prices, pd.DataFrame)
        if not out:
            return prices.to_string(index=False) if tidy else prices.to_string()
        path = self._resolve_out(out)
        suffix = path.suffix.lower()
        write: Callable[[Path], object]
        if suffix == ".parquet":
            frame = prices if tidy else prices.rename_axis("time").reset_index()
            write = partial(frame.to_parquet, index=False)
        elif suffix == ".json":
            shape = {"orient": "records", "indent": 2} if tidy else {}
            write = partial(prices.to_json, date_format="iso", **shape)
        else:
            write = partial(prices.to_csv, index=not tidy)
        replace_file(path, write)
        _log.info("Wrote %d rows to %s", len(prices), path)
        return f"Wrote {len(prices):,} rows -> {path}"

    def _check_out(self, out: str | None) -> None:
        """
        This method refuses an output file that cannot be written, before a download.

        Args:
            out (str | None): Destination file, if any.
        """
        if out:
            check_writable(self._resolve_out(out))

    @staticmethod
    def areas() -> str:
        """
        This method lists the bidding zones known by name.

        Returns:
            str: One line per zone: name, EIC code, time zone and label.
        """
        width = max(len(name) for name in AREAS)
        return "\n".join(
            f"{name:<{width}}  {area.code}  {area.tz:<17}  {area.label}"
            for name, area in AREAS.items()
        )

    def day_ahead_prices(  # ruff: ignore[too-many-parameters] - the client method plus --out/--tidy
        self,
        area: str,
        start: str,
        end: str,
        tz: str | None = None,
        out: str | None = None,
        *,
        tidy: bool = False,
    ) -> str:
        """
        This method fetches day-ahead prices for one bidding zone over [start, end).

        Prices are in EUR/MWh for most zones. For the few zones and years
        published in another currency, a warning on stderr names it, and
        ``--tidy`` gives the unit of each row.

        Args:
            area (str): A zone name (see ``areas``) or an EIC code.
            start (str): Start date, e.g. ``2024-01-01`` (UTC).
            end (str): End date, exclusive; a year, quarter or month (``2023``,
                ``2023-Q2``, ``2023-06``) covers that whole period.
            tz (str | None): Index time zone; ``local`` uses the zone's time.
            out (str | None): Write here instead of printing (CSV, ``.json``
                or ``.parquet``).
            tidy (bool): Use the tidy columns ``date`` (UTC), ``area``,
                ``value`` and ``unit``.

        Returns:
            str: The rendered prices, or a status line when ``out`` is used.
        """
        self._check_out(out)
        prices = self._client.day_ahead_prices(
            area, str(start), str(end), tz=tz, tidy=tidy
        )
        return self._emit(prices, out)

    def day_ahead_prices_spliced(
        self, start: str, end: str, out: str | None = None, *, tidy: bool = False
    ) -> str:
        """
        This method fetches German day-ahead prices across the 2018 bidding-zone split.

        Args:
            start (str): Start date, e.g. ``2015-01-01`` (UTC).
            end (str): End date, exclusive; a year, quarter or month (``2023``,
                ``2023-Q2``, ``2023-06``) covers that whole period.
            out (str | None): Write here instead of printing (CSV, ``.json``
                or ``.parquet``).
            tidy (bool): Use the tidy columns ``date`` (UTC), ``area``,
                ``value`` and ``unit``.

        Returns:
            str: The rendered prices, or a status line when ``out`` is used.
        """
        self._check_out(out)
        prices = self._client.day_ahead_prices_spliced(str(start), str(end), tidy=tidy)
        return self._emit(prices, out)

    def to_parquet(  # ruff: ignore[too-many-parameters] - mirrors day_ahead_prices
        self,
        path: str,
        area: str,
        start: str,
        end: str,
        tz: str | None = None,
        *,
        tidy: bool = False,
    ) -> str:
        """
        This method writes day-ahead prices to a Parquet file.

        Args:
            path (str): Destination ``.parquet`` path; a bare name goes to
                ``outputs/``.
            area (str): A zone name, an EIC code, or ``DE_SPLICED`` for the
                German series spliced across the 2018 split.
            start (str): Start date, e.g. ``2024-01-01`` (UTC).
            end (str): End date, exclusive; a year, quarter or month (``2023``,
                ``2023-Q2``, ``2023-06``) covers that whole period.
            tz (str | None): Time zone of the ``time`` column (default shape).
            tidy (bool): Write the tidy columns instead.

        Returns:
            str: A status line naming the file written.
        """
        target = self._client.to_parquet(
            self._resolve_out(path), area, str(start), str(end), tz=tz, tidy=tidy
        )
        return f"Wrote {target}"

    def update_csv(  # ruff: ignore[too-many-parameters] - mirrors day_ahead_prices
        self,
        path: str,
        area: str,
        start: str,
        end: str,
        tz: str | None = None,
        *,
        tidy: bool = False,
    ) -> str:
        """
        This method creates or incrementally updates a CSV of day-ahead prices.

        Keep one file per bidding zone, or use ``--tidy`` for several zones in
        one file: only the tidy columns name the zone.

        Args:
            path (str): The CSV to create or update; a bare name goes to
                ``outputs/``.
            area (str): A zone name, an EIC code, or ``DE_SPLICED``.
            start (str): Start date, e.g. ``2024-01-01`` (UTC).
            end (str): End date, exclusive; a year, quarter or month (``2023``,
                ``2023-Q2``, ``2023-06``) covers that whole period.
            tz (str | None): Time zone of the ``time`` column (default shape).
            tidy (bool): Use the tidy columns instead.

        Returns:
            str: A status line with the number of new or revised rows.
        """
        target = self._resolve_out(path)
        changed = self._client.update_csv(
            target, area, str(start), str(end), tz=tz, tidy=tidy
        )
        return f"Wrote {len(changed):,} new/revised rows -> {target}"


def _as_typed(text: str) -> str:
    """
    This function keeps a command-line value as text.

    Fire reads ``2024.10`` as the number 2024.1, so October would become
    January. Quotes around the value, which the Windows command prompt passes
    on, are dropped, as Fire does.

    Args:
        text (str): The value as typed.

    Returns:
        str: The same text, without quotes around it.
    """
    return text.strip("'\"")


# Fire keeps parse functions on the methods, so they also hold when a test calls Fire.
set_parse_fns(_Cli, dict.fromkeys(("area", "start", "end"), _as_typed))


def main() -> None:
    """
    This function runs the Fire-generated command-line interface.

    An expected error (missing token, unknown area, empty range, HTTP failure, a
    file that cannot be written) prints a concise ``Error: ...`` line and exits
    with code 1; the traceback still goes to the log (shown with ``--log-level
    DEBUG`` and always written to ``--log-file``). ``--tidy`` works before or after the command.
    """
    run(
        _Cli,
        name="pyentsoe-client",
        logger=_log,
        expected=(EntsoeError, KeyError, ValueError, OSError),
        bool_flags=("tidy",),
    )


def _utf8_pipes() -> None:
    """
    This function writes UTF-8 to stdout and stderr when they are pipes or files.

    On Windows, Python writes to a pipe or a file in the ANSI code page
    (cp1252), so non-ASCII text (area names such as Österreich) piped to another program or
    redirected to a file arrives garbled or fails to encode. An interactive
    console is left alone: Python already writes Unicode to it. The original
    streams are changed, as colorama (imported with colorlog) wraps
    ``sys.stdout`` on Windows and writes through to them.
    """
    for stream in (sys.__stdout__, sys.__stderr__):
        if isinstance(stream, io.TextIOWrapper) and not stream.isatty():
            stream.reconfigure(encoding="utf-8")


def cli() -> None:
    """
    This function runs the ``pyentsoe`` console script (and ``python -m pyentsoe``).

    The console-script wrapper passes the entry point's return value to
    ``sys.exit``; this returns ``None``, so a successful command exits 0
    after Fire has printed its output. Piped output is UTF-8.
    """
    _utf8_pipes()
    main()


if __name__ == "__main__":
    cli()
