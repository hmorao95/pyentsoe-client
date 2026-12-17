"""
Run the command-line interface as ``python -m pyentsoe``.

The ``pyentsoe`` console script runs the same :func:`pyentsoe.cli.cli`.
"""

from pyentsoe.cli import cli

if __name__ == "__main__":
    cli()
