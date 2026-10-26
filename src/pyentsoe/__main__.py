"""
Module entry point enabling ``python -m pyentsoe``.

Running the package as a module delegates to :func:`pyentsoe.cli.main`, which
launches the Fire-generated command-line interface, like the ``pyentsoe``
console script.
"""

from __future__ import annotations

from pyentsoe.cli import main

if __name__ == "__main__":
    main()
