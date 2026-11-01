"""
Command-line interface for :mod:`pyentsoe`, built with python-fire.

The ``pyentsoe`` console script and ``python -m pyentsoe`` both call
:func:`main`. The token is read only from the ``ENTSOE_API_TOKEN`` environment
variable, never from a command-line flag, so it does not land in shell history.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import pandas as pd

from pyentsoe.areas import AREAS
from pyentsoe.client import EntsoeClient
from pyentsoe.exceptions import EntsoeError

_log = logging.getLogger("pyentsoe")

# Levels accepted by the CLI's ``--log-level`` flag.
_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")

# Marks the handlers the CLI installs, so reconfiguring replaces them instead of
# stacking duplicates.
_CLI_HANDLER_FLAG = "_pyentsoe_cli_handler"


class _PlainFormatter(logging.Formatter):
    """
    A file formatter that always renders tracebacks without color.

    ``logging`` caches a record's formatted traceback in ``exc_text`` for the
    next handler. The colored console formatter (on Python 3.13+) renders it
    with ANSI color codes, which would then leak into the log file; this
    formatter ignores the cache and formats the traceback itself.
    """

    def format(self, record: logging.LogRecord) -> str:
        """
        Format a record, re-rendering any traceback as plain text.

        Args:
            record (logging.LogRecord): The record to format.

        Returns:
            str: The formatted line(s).
        """
        cached, record.exc_text = record.exc_text, None
        try:
            return super().format(record)
        finally:
            record.exc_text = cached


def _configure_logging(
    level: str = "WARNING", log_file: str | Path | None = None
) -> None:
    """
    Attach the CLI's console (and optional file) handlers to the package logger.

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

    Raises:
        ValueError: If ``level`` is not one of the accepted names.
    """
    # Imported lazily, like fire: only the CLI needs colored output.
    import colorlog

    name = str(level).upper()
    if name not in _LOG_LEVELS:
        msg = f"log_level must be one of {', '.join(_LOG_LEVELS)}, got {level!r}."
        raise ValueError(msg)
    console_level = getattr(logging, name)

    # Drop the handlers a previous call installed, keep anything else.
    for handler in list(_log.handlers):
        if getattr(handler, _CLI_HANDLER_FLAG, False):
            _log.removeHandler(handler)
            handler.close()

    console = colorlog.StreamHandler(sys.stderr)
    console.setLevel(console_level)
    console.setFormatter(
        colorlog.ColoredFormatter(
            "%(log_color)s%(asctime)s - %(levelname)s%(reset)s %(message)s",
            datefmt="%H:%M:%S",
            log_colors={
                "DEBUG": "cyan",
                "INFO": "green",
                "WARNING": "yellow",
                "ERROR": "red",
                "CRITICAL": "red,bg_white",
            },
        )
    )
    handlers: list[logging.Handler] = [console]

    if log_file:
        file_handler = logging.FileHandler(log_file, mode="a", encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(
            _PlainFormatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
        )
        handlers.append(file_handler)

    for handler in handlers:
        setattr(handler, _CLI_HANDLER_FLAG, True)
        _log.addHandler(handler)
    # The logger must pass the most verbose level any handler wants.
    _log.setLevel(logging.DEBUG if log_file else console_level)


class _Cli:
    """
    Command-line facade over :class:`EntsoeClient`, exposed through python-fire.

    Each public method becomes a subcommand. Series are returned as text;
    ``--out`` writes them to a file instead and returns a status line. A bare
    output filename is written into ``outputs/``.

    The constructor's parameters become global flags, accepted with any
    command: ``--cache-dir``, ``--log-level`` and ``--log-file``.
    """

    def __init__(
        self,
        cache_dir: str | None = None,
        log_level: str = "WARNING",
        log_file: str | None = None,
    ) -> None:
        """
        Set up CLI logging and the client; tests replace ``_client`` with a stub.

        Args:
            cache_dir (str | None): Cache raw XML responses in this folder.
            log_level (str): Console log threshold: ``DEBUG``, ``INFO``,
                ``WARNING`` (default, quiet) or ``ERROR``. Log lines go to
                stderr, so command output on stdout stays clean.
            log_file (str | None): Append a full DEBUG log with timestamps to
                this file. A bare filename is written into ``outputs/``.
        """
        _configure_logging(log_level, self._resolve_out(log_file) if log_file else None)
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

    def _emit(self, prices: pd.Series | pd.DataFrame, out: str | None) -> str:
        """
        Render prices as text, or write them to ``out``.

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
        if suffix == ".parquet":
            frame = prices if tidy else prices.rename_axis("time").reset_index()
            frame.to_parquet(path, index=False)
        elif suffix == ".json":
            if tidy:
                prices.to_json(path, orient="records", date_format="iso", indent=2)
            else:
                prices.to_json(path, date_format="iso")
        else:
            prices.to_csv(path, index=not tidy)
        _log.info("Wrote %d rows to %s", len(prices), path)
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

    def day_ahead_prices(  # ruff: ignore[too-many-arguments] - the client method plus --out/--tidy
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
        Fetch day-ahead prices (EUR/MWh) for one bidding zone over [start, end).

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
        prices = self._client.day_ahead_prices(
            area, str(start), str(end), tz=tz, tidy=tidy
        )
        return self._emit(prices, out)

    def day_ahead_prices_spliced(
        self, start: str, end: str, out: str | None = None, *, tidy: bool = False
    ) -> str:
        """
        Fetch German day-ahead prices across the 2018 bidding-zone split.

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
        prices = self._client.day_ahead_prices_spliced(str(start), str(end), tidy=tidy)
        return self._emit(prices, out)

    def to_parquet(  # ruff: ignore[too-many-arguments] - mirrors day_ahead_prices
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
        Write day-ahead prices to a Parquet file.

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

    def update_csv(  # ruff: ignore[too-many-arguments] - mirrors day_ahead_prices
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
        Create or incrementally update a CSV of day-ahead prices.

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
        # The traceback still goes to the log (shown with --log-level DEBUG and
        # always written to --log-file).
        _log.debug("Command failed", exc_info=True)
        sys.stderr.write(f"Error: {exc}\n")
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
