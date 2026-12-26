"""This module tests how output files are written over earlier ones, by the CLI and by the client's file methods."""

from __future__ import annotations  # For postponed evaluation of annotations

import os  # For telling Windows from other systems
import subprocess  # For reading access rights on Windows  # ruff: ignore[suspicious-subprocess-import] - a fixed system command
import sys  # For faking argv
from pathlib import Path  # For file paths

import fire  # For running the CLI facade through Fire
import pandas as pd  # For breaking its writers and reading back
import pytest  # For fixtures, skips and raises checks

from fakes import FAKE_TOKEN  # For the dummy token
from pyentsoe import (
    EntsoeClient,  # For writing Parquet through the library
    cli,  # For the command line
)

RANGE = ["2020-01-01", "2020-01-02"]
OLD = b"the earlier file"
NAMES = ["pt.csv", "pt.json", "pt.parquet"]


def write_out(facade: cli._Cli, path: Path) -> None:
    """This function writes prices to ``path`` with the ``--out`` flag."""
    fire.Fire(facade, command=["day-ahead-prices", "PT", *RANGE, "--out", str(path)])


def write_with(facade: cli._Cli, way: str, folder: Path) -> Path:
    """This function writes an output file in one of the package's ways and returns its path."""
    if way == "to_parquet":
        path = folder / "pt.parquet"
        EntsoeClient(FAKE_TOKEN).to_parquet(path, "PT", *RANGE)
    elif way == "update_csv":
        path = folder / "pt.csv"
        EntsoeClient(FAKE_TOKEN).update_csv(path, "PT", *RANGE)
    else:
        path = folder / way
        write_out(facade, path)
    return path


ways = pytest.mark.parametrize("way", [*NAMES, "to_parquet"])


@ways
def test_failed_write_keeps_the_earlier_file(
    cli_facade: cli._Cli,
    fake_api: list[dict[str, str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    way: str,
) -> None:
    """This function checks that a write that stops halfway leaves the earlier file, and nothing beside it."""
    path = tmp_path / ("pt.parquet" if way == "to_parquet" else way)
    path.write_bytes(OLD)

    def half(_self: object, target: Path, **_kwargs: object) -> None:
        Path(target).write_bytes(b"cut")
        msg = "disk full"
        raise OSError(msg)

    for name in ("to_csv", "to_json", "to_parquet"):
        monkeypatch.setattr(pd.DataFrame, name, half)
        monkeypatch.setattr(pd.Series, name, half, raising=False)
    with pytest.raises(OSError, match="disk full"):
        write_with(cli_facade, way, tmp_path)
    assert path.read_bytes() == OLD
    assert [p.name for p in tmp_path.iterdir()] == [path.name]


@ways
def test_refused_folder_keeps_the_earlier_file(
    cli_facade: cli._Cli,
    fake_api: list[dict[str, str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    way: str,
) -> None:
    """This function checks that a folder that takes no new file raises at once, on the first try."""
    path = tmp_path / ("pt.parquet" if way == "to_parquet" else way)
    path.write_bytes(OLD)
    tries = []

    def refuse(self: Path, *_args: object, **_kwargs: object) -> None:
        if self.name.startswith("."):
            tries.append(self)
            msg = "no new files here"
            raise PermissionError(msg)

    monkeypatch.setattr(Path, "mkdir", refuse)
    with pytest.raises(PermissionError, match="no new files here"):
        write_with(cli_facade, way, tmp_path)
    assert len(tries) == 1
    assert path.read_bytes() == OLD
    assert [p.name for p in tmp_path.iterdir()] == [path.name]


@ways
def test_read_only_file_is_refused_before_the_download(
    cli_facade: cli._Cli, fake_api: list[dict[str, str]], tmp_path: Path, way: str
) -> None:
    """This function checks that a read-only file is refused under its own name, without a request."""
    path = tmp_path / ("pt.parquet" if way == "to_parquet" else way)
    path.write_bytes(OLD)
    path.chmod(0o444)
    if os.access(path, os.W_OK):  # pragma: no cover - only for root
        pytest.skip("this account may write to read-only files")
    try:
        with pytest.raises(PermissionError, match=path.name):
            write_with(cli_facade, way, tmp_path)
        assert path.read_bytes() == OLD
    finally:
        path.chmod(0o666)
    assert not fake_api


def test_missing_folder_is_named(
    fake_api: list[dict[str, str]], tmp_path: Path
) -> None:
    """This function checks that ``to_parquet`` does not create the folder of its file."""
    path = tmp_path / "no" / "pt.parquet"
    with pytest.raises(OSError, match="non-existent directory"):
        EntsoeClient(FAKE_TOKEN).to_parquet(path, "PT", *RANGE)
    assert not path.parent.exists()


@ways
def test_link_goes_on_pointing_to_its_file(
    cli_facade: cli._Cli, fake_api: list[dict[str, str]], tmp_path: Path, way: str
) -> None:
    """This function checks that writing to a link replaces the file it points to."""
    folder = tmp_path / "data"
    folder.mkdir()
    link = tmp_path / ("pt.parquet" if way == "to_parquet" else way)
    target = folder / f"real{link.suffix}"
    target.write_bytes(OLD)
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("links may not be made here")
    write_with(cli_facade, way, tmp_path)
    assert link.is_symlink()
    assert target.read_bytes() != OLD
    assert [p.name for p in folder.iterdir()] == [target.name]


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such modes")
@ways
def test_existing_file_keeps_its_mode(
    cli_facade: cli._Cli, fake_api: list[dict[str, str]], tmp_path: Path, way: str
) -> None:
    """This function checks that a file open to its group stays so."""
    path = tmp_path / ("pt.parquet" if way == "to_parquet" else way)
    path.write_bytes(OLD)
    path.chmod(0o664)
    write_with(cli_facade, way, tmp_path)
    assert path.read_bytes() != OLD
    assert path.stat().st_mode & 0o777 == 0o664


@pytest.mark.skipif(os.name != "nt", reason="icacls is a Windows command")
@pytest.mark.parametrize("way", [*NAMES, "to_parquet", "update_csv"])
def test_written_file_has_the_usual_access_rights(
    cli_facade: cli._Cli, fake_api: list[dict[str, str]], tmp_path: Path, way: str
) -> None:
    """
    This function checks that other accounts may read the file as they may one written directly.

    ``update_csv`` leaves the writing to wrapkit, which does this from 0.11.10 on.
    """

    def icacls(name: str, *change: str) -> list[bytes]:
        command = Path(os.environ["SYSTEMROOT"]) / "System32" / "icacls.exe"
        done = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - a fixed system command
            [command, name, *change], cwd=tmp_path, capture_output=True, check=True
        )
        return done.stdout.replace(name.encode(), b"").split()

    # pytest's folder is private; this one is open to every account for reading.
    folder = tmp_path / "shared"
    folder.mkdir()
    icacls("shared", "/grant", "*S-1-1-0:(OI)(CI)(R)")
    (folder / "direct").write_bytes(OLD)
    path = write_with(cli_facade, way, folder)
    rights = icacls(f"shared\\{path.name}")
    assert any(right.endswith(b":(I)(R)") for right in rights)
    assert rights == icacls("shared\\direct")


def test_same_content_as_written_directly(
    cli_facade: cli._Cli, fake_api: list[dict[str, str]], tmp_path: Path
) -> None:
    """This function checks the bytes of each format, and that ``.csv.gz`` is still compressed."""
    prices = EntsoeClient(FAKE_TOKEN).day_ahead_prices("PT", *RANGE)
    direct = tmp_path / "direct"
    for name in (*NAMES, "pt.csv.gz"):
        write_out(cli_facade, tmp_path / name)
    prices.to_csv(direct, index=True)
    assert (tmp_path / "pt.csv").read_bytes() == direct.read_bytes()
    table = pd.read_csv(tmp_path / "pt.csv.gz", compression="gzip")
    assert table.equals(pd.read_csv(tmp_path / "pt.csv"))
    prices.to_json(direct, date_format="iso")
    assert (tmp_path / "pt.json").read_bytes() == direct.read_bytes()
    prices.rename_axis("time").reset_index().to_parquet(direct, index=False)
    assert (tmp_path / "pt.parquet").read_bytes() == direct.read_bytes()


def test_file_that_cannot_be_written_gives_one_line(
    fake_api: list[dict[str, str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """This function checks that the command line names the file and prints no traceback."""
    monkeypatch.setenv("ENTSOE_API_TOKEN", FAKE_TOKEN)
    folder = tmp_path / "taken.csv"
    folder.mkdir()
    monkeypatch.setattr(
        sys,
        "argv",
        ["pyentsoe", "day-ahead-prices", "PT", *RANGE, "--out", str(folder)],
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    shown = capsys.readouterr().err
    assert shown.startswith("Error: ")
    assert "taken.csv" in shown
    assert "Traceback" not in shown
    assert not fake_api
