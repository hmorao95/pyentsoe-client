"""This module tests ``python -m pyentsoe``."""

from __future__ import annotations  # For postponed evaluation of annotations

import os  # For the subprocess environment
import runpy  # For running the package as __main__
import subprocess  # For running python -m pyentsoe  # ruff: ignore[suspicious-subprocess-import] - runs python -m pyentsoe --help
import sys  # For the module cache and the interpreter path
from typing import TYPE_CHECKING  # For imports needed only by the type checker

import fire  # For stubbing out Fire

from fakes import ROOT  # For the src path
from pyentsoe import __main__ as entry  # For the __main__ module
from pyentsoe import cli  # For the CLI module

if TYPE_CHECKING:
    import pytest  # For the MonkeyPatch type


def test_main_module_runs_cli() -> None:
    """This function checks that ``python -m pyentsoe`` runs the console-script entry point."""
    assert vars(entry)["cli"] is cli.cli


def test_module_entry_point(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that ``python -m pyentsoe`` runs the CLI."""
    seen: list[object] = []
    # Imported above; runpy warns when it re-runs a module already loaded.
    monkeypatch.delitem(sys.modules, "pyentsoe.__main__")
    monkeypatch.setattr(cli, "_utf8_pipes", lambda: None)
    monkeypatch.setattr(fire, "Fire", lambda component, **_k: seen.append(component))
    runpy.run_module("pyentsoe", run_name="__main__")
    assert seen == [cli._Cli]


def test_python_dash_m_help() -> None:
    """This function checks that ``python -m pyentsoe --help`` shows the help and exits 0."""
    result = subprocess.run(
        [sys.executable, "-m", "pyentsoe", "--help"],
        capture_output=True,
        text=True,
        check=False,
        env={
            "PAGER": "cat",
            "PYTHONPATH": str(ROOT / "src"),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        },
        timeout=120,
    )
    assert result.returncode == 0
    assert "--log_level" in result.stdout + result.stderr
