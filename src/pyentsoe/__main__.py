"""
This module runs the command-line interface as ``python -m pyentsoe``.

The ``pyentsoe-client`` console script runs the same :func:`pyentsoe.cli.cli`.
"""

from pyentsoe.cli import cli  # For the CLI entry point

if __name__ == "__main__":
    cli()
