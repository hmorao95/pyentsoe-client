"""This module tests :mod:`pyentsoe.cli`; the network is faked throughout."""

from __future__ import annotations  # For postponed evaluation of annotations

import json  # For reading the JSON output
import logging  # For log levels and the package logger
import sys  # For faking argv and the standard streams
from pathlib import Path  # For the output and log paths

import colorlog  # For spotting the coloured console formatter
import fire  # For running the CLI facade through Fire
import pandas as pd  # For reading back Parquet output
import pytest  # For fixtures, output capture and raises checks

import pyentsoe  # For the package's zone table
from pyentsoe import (
    EntsoeAuthError,  # For a stub client failure
    EntsoeClient,  # For registering a token to be masked
    cli,  # For the CLI module under test
)


def test_cli_areas(cli_facade: cli._Cli) -> None:
    """This function checks that ``areas`` lists every known zone."""
    out = fire.Fire(cli_facade, command=["areas"])
    assert "10YPT-REN------W" in out
    assert len(out.splitlines()) == len(pyentsoe.AREAS)


def test_cli_prices_print_and_write(cli_facade: cli._Cli, tmp_path: Path) -> None:
    """This function checks that prices print as text or go to CSV/JSON under ``outputs/``."""
    out = fire.Fire(
        cli_facade, command=["day-ahead-prices", "PT", "2020-01-01", "2020-01-02"]
    )
    assert "2020" in out
    status = fire.Fire(
        cli_facade,
        command=[
            "day-ahead-prices",
            "PT",
            "2020-01-01",
            "2020-01-02",
            "--out",
            "pt.csv",
        ],
    )
    assert status.startswith("Wrote 2 rows")
    assert (tmp_path / "outputs" / "pt.csv").exists()
    fire.Fire(
        cli_facade,
        command=[
            "day-ahead-prices-spliced",
            "2020-01-01",
            "2020-01-02",
            "--out",
            "de.json",
        ],
    )
    saved = json.loads((tmp_path / "outputs" / "de.json").read_text("utf-8"))
    assert list(saved.values()) == [2020, 2020]
    nested = tmp_path / "sub" / "x.csv"
    fire.Fire(
        cli_facade,
        command=[
            "day-ahead-prices",
            "FR",
            "2020-01-01",
            "2020-01-02",
            "--out",
            str(nested),
        ],
    )
    assert nested.exists()


def test_cli_year_range_is_the_whole_year(
    cli_facade: cli._Cli, fake_api: list[dict[str, str]]
) -> None:
    """This function checks that ``day-ahead-prices PT 2023 2023`` fetches all of 2023 (fire passes ints)."""
    out = fire.Fire(cli_facade, command=["day-ahead-prices", "PT", "2023", "2023"])
    assert "2023" in out
    assert fake_api[0]["periodStart"] == "202301010000"
    assert fake_api[0]["periodEnd"] == "202401010000"


@pytest.mark.parametrize(
    ("label", "bounds"),
    [
        ("2024.10", ("202410010000", "202411010000")),
        ("2024.1", ("202401010000", "202402010000")),
        ("2024.06", ("202406010000", "202407010000")),
        ("202410", ("202410010000", "202411010000")),
        ("2024-10", ("202410010000", "202411010000")),
        ("2024-Q4", ("202410010000", "202501010000")),
        ("2024", ("202401010000", "202501010000")),
        ("'2024.10'", ("202410010000", "202411010000")),
    ],
)
@pytest.mark.parametrize(
    "command",
    [
        ["day-ahead-prices", "PT"],
        ["day-ahead-prices-spliced"],
        ["to-parquet", "p.parquet", "PT"],
        ["update-csv", "p.csv", "PT"],
    ],
    ids=["prices", "spliced", "parquet", "csv"],
)
def test_dates_on_the_command_line_are_read_as_typed(
    cli_facade: cli._Cli,
    fake_api: list[dict[str, str]],
    command: list[str],
    label: str,
    bounds: tuple[str, str],
) -> None:
    """This function checks that ``2024.10`` is October: Fire would make it the number 2024.1, January."""
    fire.Fire(cli_facade, command=[*command, label, "--end", label])
    assert (fake_api[0]["periodStart"], fake_api[-1]["periodEnd"]) == bounds


def test_main_turns_errors_into_exit_code(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """This function checks that expected errors print one line and exit with code 1."""

    def boom(*_a: object, **_k: object) -> None:
        msg = "no token"
        raise EntsoeAuthError(msg)

    monkeypatch.setattr(fire, "Fire", boom)
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    assert "Error: no token" in capsys.readouterr().err


def test_main_masks_the_token_in_an_unexpected_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """This function checks that an unexpected error exits 1 and its printed traceback has the token masked."""
    canary = "44444444-canary-0000-000000000000"
    EntsoeClient(canary)

    def boom(*_a: object, **_k: object) -> None:
        msg = f"failed at https://web-api.tp.entsoe.eu/api?securityToken={canary}"
        raise RuntimeError(msg)

    monkeypatch.setattr(fire, "Fire", boom)
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "RuntimeError: failed at" in err
    assert "securityToken=***" in err
    assert canary not in err


def test_cli_write_is_logged(
    cli_facade: cli._Cli, caplog: pytest.LogCaptureFixture
) -> None:
    """This function checks that writing an extract is reported at INFO."""
    with caplog.at_level(logging.INFO, logger="pyentsoe"):
        fire.Fire(
            cli_facade,
            command=[
                "day-ahead-prices",
                "PT",
                "2020-01-01",
                "2020-01-02",
                "--out",
                "pt.csv",
            ],
        )
    assert f"Wrote 2 rows to {Path('outputs') / 'pt.csv'}" in caplog.text


def test_configure_logging_rejects_unknown_level() -> None:
    """This function checks that a misspelled level is a clear error, not a silent default."""
    with pytest.raises(ValueError, match="log_level must be one of"):
        cli._configure_logging("loud")


def test_configure_logging_does_not_stack_handlers() -> None:
    """This function checks that reconfiguring replaces the CLI handlers instead of adding more."""
    cli._configure_logging("INFO")
    cli._configure_logging("DEBUG")
    log = logging.getLogger("pyentsoe")
    ours = [h for h in log.handlers if getattr(h, cli._CLI_HANDLER_FLAG, False)]
    assert len(ours) == 1
    assert log.level == logging.DEBUG


def test_configure_logging_console_goes_to_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """This function checks that console log lines go to stderr so stdout stays pipeable."""
    cli._configure_logging("INFO")
    logging.getLogger("pyentsoe").info("hello from the log")
    captured = capsys.readouterr()
    assert "hello from the log" in captured.err
    assert "hello from the log" not in captured.out


def test_configure_logging_file_gets_debug(tmp_path: Path) -> None:
    """This function checks that the log file records DEBUG lines even when the console is quieter."""
    log_file = tmp_path / "run.log"
    cli._configure_logging("WARNING", str(log_file))
    logging.getLogger("pyentsoe").debug("detail for the file")
    text = log_file.read_text(encoding="utf-8")
    assert "pyentsoe - DEBUG - detail for the file" in text


@pytest.mark.parametrize(
    "command",
    [
        ["--log-level", "info", "areas"],
        ["areas", "--log-level", "info"],
    ],
)
def test_cli_log_level_flag(
    command: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """This function checks that --log-level works before or after the subcommand."""
    out = fire.Fire(cli._Cli, command=command)
    assert "10YPT-REN------W" in out
    assert logging.getLogger("pyentsoe").level == logging.INFO
    assert "INFO" not in capsys.readouterr().out


def test_cli_bare_log_file_goes_to_outputs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """This function checks that a bare --log-file name is written into ``outputs/``."""
    monkeypatch.chdir(tmp_path)
    fire.Fire(cli._Cli, command=["areas", "--log-file", "run.log"])
    logging.getLogger("pyentsoe").debug("into the file")
    assert "into the file" in (tmp_path / "outputs" / "run.log").read_text("utf-8")


def _raise_kaboom() -> None:
    """This function raises an error, so a test can log a real traceback."""
    msg = "kaboom"
    raise RuntimeError(msg)


def test_log_file_traceback_has_no_color(tmp_path: Path) -> None:
    """This function checks that a traceback colored on the console is written plain to the log file."""
    log_file = tmp_path / "run.log"
    cli._configure_logging("DEBUG", str(log_file))
    log = logging.getLogger("pyentsoe")
    for handler in log.handlers:
        if isinstance(handler.formatter, colorlog.ColoredFormatter):
            handler.formatter.force_color = True
    try:
        _raise_kaboom()
    except RuntimeError as exc:
        log.debug("Command failed", exc_info=exc)
    text = log_file.read_text(encoding="utf-8")
    assert "RuntimeError: kaboom" in text
    assert "\x1b[" not in text


def test_main_writes_traceback_to_log_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """This function checks that on an expected error the log file keeps the full traceback."""
    log_file = tmp_path / "entsoe.log"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pyentsoe",
            "--log-file",
            str(log_file),
            "day-ahead-prices",
            "FR",
            "2020-01-01",
            "2020-01-02",
        ],
    )
    monkeypatch.delenv("ENTSOE_API_TOKEN", raising=False)
    with pytest.raises(SystemExit):
        cli.main()
    text = log_file.read_text(encoding="utf-8")
    assert "Command failed" in text
    assert "Traceback" in text


def test_cli_tidy_parquet_and_update(cli_facade: cli._Cli, tmp_path: Path) -> None:
    """This function checks that --tidy, .parquet output, to-parquet and update-csv work through fire."""
    base = ["PT", "2020-01-01", "2020-01-02"]
    out = fire.Fire(cli_facade, command=["day-ahead-prices", *base, "--tidy"])
    assert "EUR/MWh" in out
    assert "date" in out.splitlines()[0]
    fire.Fire(cli_facade, command=["day-ahead-prices", *base, "--out", "a.parquet"])
    assert list(pd.read_parquet(tmp_path / "outputs" / "a.parquet").columns) == [
        "time",
        "price",
    ]
    fire.Fire(
        cli_facade,
        command=["day-ahead-prices", *base, "--tidy", "--out", "t.json"],
    )
    records = json.loads((tmp_path / "outputs" / "t.json").read_text("utf-8"))
    assert records[0]["area"] == "PT"
    fire.Fire(
        cli_facade,
        command=["day-ahead-prices-spliced", "2020-01-01", "2020-01-02", "--tidy"],
    )
    status = fire.Fire(cli_facade, command=["to-parquet", "b.parquet", *base, "--tidy"])
    assert status == f"Wrote {Path('outputs') / 'b.parquet'}"
    assert "unit" in pd.read_parquet(tmp_path / "outputs" / "b.parquet").columns
    first = fire.Fire(cli_facade, command=["update-csv", "u.csv", *base, "--tidy"])
    assert first.startswith("Wrote 2 new/revised rows")
    again = fire.Fire(cli_facade, command=["update-csv", "u.csv", *base, "--tidy"])
    assert again.startswith("Wrote 0 new/revised rows")
    fire.Fire(
        cli_facade, command=["day-ahead-prices", *base, "--tidy", "--out", "c.csv"]
    )
    assert pd.read_csv(tmp_path / "outputs" / "c.csv").columns[0] == "date"


def test_utf8_pipes(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that piped standard streams are switched to UTF-8."""

    class Stream:
        def __init__(self) -> None:
            """This method starts in the Windows ANSI code page."""
            self.encoding = "cp1252"

        @staticmethod
        def isatty() -> bool:
            """This method pretends to be a pipe."""
            return False

        def reconfigure(self, encoding: str) -> None:
            """This method takes the new encoding."""
            self.encoding = encoding

    piped = Stream()
    monkeypatch.setattr("pyentsoe.cli.io.TextIOWrapper", Stream)
    monkeypatch.setattr(sys, "__stdout__", piped)
    monkeypatch.setattr(sys, "__stderr__", None)
    cli._utf8_pipes()
    assert piped.encoding == "utf-8"


def test_cli_runs_main(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that the console-script target sets up the pipes, then runs main."""
    calls: list[str] = []
    monkeypatch.setattr(cli, "_utf8_pipes", lambda: calls.append("pipes"))
    monkeypatch.setattr(cli, "main", lambda: calls.append("main"))
    cli.cli()
    assert calls == ["pipes", "main"]
