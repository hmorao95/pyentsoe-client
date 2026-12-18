"""
This module downloads one month of Portuguese and Spanish day-ahead prices and prints the spread.

Set the token first, then run the script::

    export ENTSOE_API_TOKEN=...
    uv run python examples/quickstart.py
"""

from __future__ import annotations  # For postponed evaluation of annotations

from pyentsoe import EntsoeClient  # For the ENTSO-E client

#: Absolute spread, in EUR/MWh, above which two zones count as decoupled.
SPREAD_TOLERANCE = 0.01


def main() -> None:
    """This function fetches March 2024 prices for Portugal and Spain and summarises their spread."""
    client = EntsoeClient()
    pt = client.day_ahead_prices("PT", "2024-03-01", "2024-04-01").resample("1h").mean()
    es = client.day_ahead_prices("ES", "2024-03-01", "2024-04-01").resample("1h").mean()
    spread = (pt - es).dropna()
    print(f"hours: {len(spread)}")
    print(f"mean PT minus ES spread: {spread.mean():.2f} EUR/MWh")
    print(f"hours with a spread: {(spread.abs() > SPREAD_TOLERANCE).mean():.1%}")


if __name__ == "__main__":
    main()
