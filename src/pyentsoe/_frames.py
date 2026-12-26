"""
This module provides private helpers for the opt-in outputs and the incremental CSV updates.

The client's data methods call :func:`finish_tidy` and :func:`as_polars` at the
end, and :meth:`~pyentsoe.EntsoeClient.update_csv` and
:meth:`~pyentsoe.EntsoeClient.new_observations` are thin wrappers over
:func:`update_csv_file` and :func:`new_rows`. The tidy shape, polars conversion
and CSV updates come from ``wrapkit``, shared with the other API wrappers;
:func:`replace_file` writes the other files.

:func:`new_rows` keeps its own comparison here: the default shape's ``time``
key is timezone-aware, so stored and fresh rows are compared in UTC, which
keeps rows written in local time (with changing UTC offsets) matching.
:func:`update_csv_file` hands the update to wrapkit's ``update_frame``, which
compares timestamp keys in UTC too and writes the file with the same bytes on
every run.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import os  # For telling Windows from other systems
import secrets  # For a folder name that is not in use
import shutil  # For the file mode and for removing the folder
from pathlib import Path  # For the Parquet and CSV paths
from typing import TYPE_CHECKING  # For imports needed only by the type checker

import pandas as pd  # For the frames read, compared and written
from wrapkit.frames import as_polars as _as_polars  # For the polars conversion
from wrapkit.frames import tidy_frame  # For the shared tidy layout
from wrapkit.incremental import update_frame  # For updating a stored CSV in one call
from wrapkit.log import package_logger  # For the package's logger

if TYPE_CHECKING:
    from collections.abc import (
        Callable,  # For the type of the writers
        Hashable,  # For the key-column dtype map's type
    )

    import polars as pl  # For the polars return type

_log = package_logger("pyentsoe")

#: Distribution name, quoted in the missing-polars hint.
_DIST = "pyentsoe-client"

#: Columns that hold measured values; every other column (bar ``unit``) is part
#: of a row's key in :func:`key_columns`.
VALUE_COLUMNS = ("price", "value")

#: Text written for a timestamp key when comparing rows.
_KEY_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S"

#: Give a long frame the tidy column order, dtypes and sort order: exactly
#: ``date``, the dimensions, ``value`` (float64) and ``unit`` (string), sorted by
#: the dimensions then ``date``.
finish_tidy = tidy_frame


def as_polars(frame: pd.DataFrame) -> pl.DataFrame:
    """
    This function converts a pandas DataFrame to polars, importing polars lazily.

    Args:
        frame (pd.DataFrame): The frame to convert.

    Returns:
        pl.DataFrame: The same rows and columns as a polars DataFrame; an
        ``ImportError`` naming the ``polars`` extra if polars is missing.
    """
    return _as_polars(frame, _DIST)


def check_writable(path: Path) -> None:
    """
    This function refuses a read-only or locked file, or a folder, as a destination.

    It is called before a download, so that the prices are not fetched in vain.
    A file that does not exist yet, and a device such as ``/dev/stdout``, pass.

    Args:
        path (Path): The file to be written.
    """
    if path.is_file() or path.is_dir():
        with path.open("ab"):
            pass


def replace_file(path: Path, write: Callable[[Path], object]) -> None:
    """
    This function lets ``write`` make a new file and moves it to ``path`` once it is complete.

    A write that fails halfway (a full disk, a stopped program) so leaves an
    earlier file of that name as it was. As when a file is written in place, an
    existing one keeps its mode, a read-only or locked one is refused, the file
    a link points to is the one replaced, and a device such as ``/dev/stdout`` is
    written directly.

    The new file lies in a folder of its own beside ``path``, under the same
    name, from which pandas infers a compression. The folder is not made with
    ``tempfile``: on Windows a file moved out of such a folder stays closed to
    other accounts, and where no file may be added ``tempfile`` tries names
    without end.

    Args:
        path (Path): The destination.
        write (Callable[[Path], object]): Writes the file to the path it is given.

    Raises:
        OSError: If the folder of ``path`` does not exist or takes no new file,
            or ``path`` may not be written.
    """
    if path.exists() and not path.is_file():
        write(path)
        return
    target = path.resolve() if path.is_symlink() else path
    if not target.parent.is_dir():
        msg = f"Cannot save file into a non-existent directory: '{target.parent}'"
        raise OSError(msg)
    check_writable(target)
    folder = target.with_name(f".pyentsoe-{secrets.token_hex(8)}")
    # On Windows the mode 0o700 would make the folder private, as tempfile does.
    folder.mkdir(mode=0o777 if os.name == "nt" else 0o700)
    try:
        draft = folder / path.name
        write(draft)
        if target.exists():
            shutil.copymode(target, draft)
        draft.replace(target)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def write_parquet(frame: pd.DataFrame, path: str | Path) -> Path:
    """
    This function writes a frame to Parquet without its index and logs the row count.

    Args:
        frame (pd.DataFrame): The rows to write.
        path (str | Path): Destination ``.parquet`` path.

    Returns:
        Path: The path that was written.
    """
    path = Path(path)
    replace_file(path, lambda draft: frame.to_parquet(draft, index=False))
    _log.info("Wrote %d rows to %s", len(frame), path)
    return path


# -- incremental updates ----------------------------------------------------
def key_columns(frame: pd.DataFrame) -> list[str]:
    """
    This function returns the columns that identify a row: all but the value and unit columns.

    In the default shape that is the timestamp column; in the tidy shape it is
    ``date`` plus the dimension columns (``date`` is the only time column there,
    so it has to be part of the key).

    Args:
        frame (pd.DataFrame): A fetched frame.

    Returns:
        list[str]: The key columns, in frame order.
    """
    return [c for c in frame.columns if c not in VALUE_COLUMNS and c != "unit"]


def _value_columns(frame: pd.DataFrame) -> list[str]:
    """
    This function returns the value columns present in ``frame``.

    Args:
        frame (pd.DataFrame): A fetched frame.

    Returns:
        list[str]: The measured-value columns, in frame order.
    """
    return [c for c in frame.columns if c in VALUE_COLUMNS]


def _key_text(column: pd.Series, reference: pd.Series) -> pd.Series:
    """
    This function renders one key column as comparable text.

    A CSV round trip turns timestamps into strings (with their UTC offset) and
    codes into numbers or text, so both sides are normalised the same way:
    timestamps are parsed and written in UTC when ``reference`` is tz-aware,
    everything else is cast to string, and missing values become ``""``.

    Args:
        column (pd.Series): The column to render (fresh or stored).
        reference (pd.Series): The freshly fetched column, which sets the type.

    Returns:
        pd.Series: The column as strings, on ``column``'s index.
    """
    if pd.api.types.is_datetime64_any_dtype(reference):
        aware = isinstance(reference.dtype, pd.DatetimeTZDtype)
        stamps = pd.to_datetime(column, utc=aware, errors="coerce")
        return stamps.dt.strftime(_KEY_TIME_FORMAT).fillna("")
    as_object = column.astype(object)
    return as_object.where(column.notna(), "").astype(str)


def read_existing(
    existing: pd.DataFrame | str | Path, fresh: pd.DataFrame
) -> pd.DataFrame:
    """
    This function loads a prior extract as a DataFrame.

    A path is read as CSV with its key columns as strings (so codes such as
    ``0042`` or an id column with gaps keep their exact text); a missing file is
    an empty extract. A DataFrame is copied, so the caller's frame is untouched.

    Args:
        existing (pd.DataFrame | str | Path): The prior extract or a CSV path.
        fresh (pd.DataFrame): The freshly fetched frame (sets the key columns).

    Returns:
        pd.DataFrame: The prior extract; empty if the file does not exist or
        is blank.
    """
    if isinstance(existing, pd.DataFrame):
        return existing.copy()
    path = Path(existing)
    if not path.exists():
        return fresh.iloc[0:0].copy()
    try:
        header = pd.read_csv(path, nrows=0).columns
    except pd.errors.EmptyDataError:
        # A zero-byte or blank file holds no prior extract.
        return fresh.iloc[0:0].copy()
    # Hashable keys: older pandas-stubs (Python 3.10) type the mapping that way.
    text_keys: dict[Hashable, type[str]] = {
        c: str for c in key_columns(fresh) if c in header
    }
    return pd.read_csv(path, dtype=text_keys)


def select_new(
    fresh: pd.DataFrame,
    existing: pd.DataFrame,
    *,
    include_revisions: bool = True,
) -> pd.DataFrame:
    """
    This function returns the rows of ``fresh`` that are new (or revised) versus ``existing``.

    A fresh row is new when its key is absent from ``existing``. With
    ``include_revisions``, a row whose key exists but whose value differs is
    selected too (a missing stored value that is now filled counts as revised;
    two missing values count as equal).

    Args:
        fresh (pd.DataFrame): The freshly fetched frame.
        existing (pd.DataFrame): The prior extract.
        include_revisions (bool): Also select rows whose value has changed.

    Returns:
        pd.DataFrame: The selected rows of ``fresh``, index reset.

    Raises:
        ValueError: If ``existing`` lacks one of the key columns (for example a
            default-shape file compared with a tidy fetch).
    """
    fresh = fresh.reset_index(drop=True)
    if fresh.empty or existing.empty:
        return fresh
    keys = key_columns(fresh)
    missing = [k for k in keys if k not in existing.columns]
    if missing:
        msg = (
            f"The existing extract has no {', '.join(missing)} column(s); was it "
            "written in the other shape (tidy=True versus the default)?"
        )
        raise ValueError(msg)
    existing = existing.reset_index(drop=True)
    left = pd.DataFrame({k: _key_text(fresh[k], fresh[k]) for k in keys})
    right = pd.DataFrame({k: _key_text(existing[k], fresh[k]) for k in keys})
    values = [c for c in _value_columns(fresh) if c in existing.columns]
    for col in values:
        right[f"_prev_{col}"] = pd.to_numeric(existing[col], errors="coerce")
    right["_seen"] = 1
    right = right.drop_duplicates(subset=keys, keep="last")
    merged = left.merge(right, on=keys, how="left")
    seen = merged["_seen"].notna()
    selected = ~seen
    if include_revisions:
        for col in values:
            current = pd.to_numeric(fresh[col], errors="coerce")
            previous = merged[f"_prev_{col}"]
            differs = (current != previous) & ~(current.isna() & previous.isna())
            selected |= seen & differs
    return fresh[selected.to_numpy()].reset_index(drop=True)


def _check_area_case(stored: pd.DataFrame, fresh: pd.DataFrame) -> None:
    """
    This function refuses an extract that spells the fetched zone in another case.

    Up to version 0.4.0 the ``area`` column kept a code as typed, so a file may
    hold ``10yfr-rte------c``. The zone is part of a row's key: every fetched
    row would count as new and be stored a second time.

    Args:
        stored (pd.DataFrame): The prior extract, or its ``area`` column alone.
        fresh (pd.DataFrame): The freshly fetched frame.

    Raises:
        ValueError: If a stored zone differs from the fetched one in case only.
    """
    if "area" not in stored or "area" not in fresh:
        return
    zones = set(fresh["area"])
    for area in stored["area"].dropna().astype(str).unique():
        if area not in zones and area.upper() in zones:
            msg = (
                f"The existing extract spells the area {area!r}, and it is now "
                f"{area.upper()!r}. Write its area column in upper case, or delete "
                "the file and fetch it again."
            )
            raise ValueError(msg)


def _check_quarter_hours(stored: pd.DataFrame, fresh: pd.DataFrame) -> None:
    """
    This function refuses an extract with quarter-hour prices in hours whose fetched price is hourly.

    Up to version 0.4.0 prices of an intraday auction could be stored as
    day-ahead prices. An update would replace the one on the hour and keep the
    others. Times after the last fetched one are left alone: a range that ends
    at 10:15 has the price of 10:00 and not that of 10:15.

    Args:
        stored (pd.DataFrame): The prior extract, or its time and ``area`` columns.
        fresh (pd.DataFrame): The freshly fetched frame.

    Raises:
        ValueError: If a stored time lies between two fetched hourly prices.
    """
    column = "date" if "date" in fresh else "time"
    if column not in stored or column not in fresh:
        return
    if "area" in stored and "area" in fresh:
        stored = stored[stored["area"].isin(fresh["area"])]
    new = pd.DatetimeIndex(pd.to_datetime(fresh[column], utc=True))
    old = pd.DatetimeIndex(
        pd.to_datetime(stored[column], utc=True, format="ISO8601", errors="coerce")
    )
    extra = old[~old.isin(new) & old.floor("h").isin(new) & (old < new.max())]
    if len(extra):
        msg = (
            "The existing extract has prices within hours whose day-ahead price is "
            f"hourly, the first at {extra.min():%Y-%m-%d %H:%M} UTC. Version 0.4.0 and "
            "earlier could store intraday prices there. Delete the file and fetch the "
            "whole range again."
        )
        raise ValueError(msg)


def new_rows(
    existing: pd.DataFrame | str | Path,
    fresh: pd.DataFrame,
    *,
    include_revisions: bool = True,
) -> pd.DataFrame:
    """
    This function returns the rows of ``fresh`` missing from (or revised against) ``existing``.

    Args:
        existing (pd.DataFrame | str | Path): The prior extract or a CSV path.
        fresh (pd.DataFrame): The freshly fetched frame.
        include_revisions (bool): Also return rows whose value has changed.

    Returns:
        pd.DataFrame: The new (and revised) rows.
    """
    prior = read_existing(existing, fresh)
    _check_area_case(prior, fresh)
    _check_quarter_hours(prior, fresh)
    new = select_new(fresh, prior, include_revisions=include_revisions)
    _log.info("%d new/revised rows versus the existing extract", len(new))
    return new


def update_csv_file(path: str | Path, fresh: pd.DataFrame) -> pd.DataFrame:
    """
    This function upserts ``fresh`` into the CSV at ``path`` and returns the changed rows.

    The update is wrapkit's ``update_frame``: the first run writes ``fresh``
    whole; later runs keep stored rows absent from ``fresh``, overwrite revised
    values and append new keys. Rows are sorted by the key (``date`` last) and
    the file has the same bytes on every run; if nothing changed it is left
    untouched. Timestamp keys are compared in UTC, so rows written in local
    time (with changing UTC offsets) still match. A zero-byte or blank file
    counts as no prior extract.

    Args:
        path (str | Path): The CSV to create or update.
        fresh (pd.DataFrame): The freshly fetched frame.

    Returns:
        pd.DataFrame: The new and revised rows; empty if already up to date.

    Raises:
        SchemaChangeError: If the stored file has other columns than ``fresh``
            (for example a default-shape file updated with a tidy fetch); a
            ``ValueError``, raised by wrapkit's ``update_frame``.
    """  # ruff: ignore[extraneous-docstring-exception] - raised by update_frame
    path = Path(path)
    fresh = fresh.reset_index(drop=True)
    if path.exists() and path.stat().st_size and not path.read_bytes().strip():
        # A blank file holds no extract; wrapkit reads a zero-byte file as a
        # first run.
        path.write_bytes(b"")
    if path.exists() and path.stat().st_size:
        columns = {"area", "date", "time"}
        stored = pd.read_csv(path, usecols=lambda name: name in columns, dtype=str)
        _check_area_case(stored, fresh)
        _check_quarter_hours(stored, fresh)
    keys = key_columns(fresh)
    dates = [k for k in keys if pd.api.types.is_datetime64_any_dtype(fresh[k])]
    order = [k for k in keys if k != "date"] + (["date"] if "date" in keys else [])
    values = _value_columns(fresh)
    result = update_frame(
        path,
        fresh,
        keys,
        order,
        value_cols=values,
        number_cols=values,
        text_cols=[k for k in keys if k not in dates],
        date_cols=dates,
    )
    if result.created:
        _log.info("Created %s with %d rows", path, result.rows)
    elif not result.written:
        _log.info("%s is already up to date", path)
    else:
        _log.info(
            "Upserted %d new/revised rows into %s (%d rows total)",
            len(result.changes),
            path,
            result.rows,
        )
    return result.changes
