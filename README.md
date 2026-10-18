# pyentsoe

A small Python client for the **ENTSO-E Transparency Platform** REST API
(`https://web-api.tp.entsoe.eu/api`). It returns day-ahead electricity prices by
bidding zone as `pandas` series, caches raw responses for reproducibility, and keeps
your token out of your code.

## Install

Requires Python 3.10 or later.

```bash
uv add git+https://github.com/hmorao95/pyentsoe.git
# or, with pip:
pip install git+https://github.com/hmorao95/pyentsoe.git
```

## Token

The API needs a free personal token. Register on the Transparency Platform, then
email `transparency@entsoe.eu` with the subject "Restful API access". Expose the
token as an environment variable:

```bash
export ENTSOE_API_TOKEN=xxxxxxxx        # macOS / Linux
set ENTSOE_API_TOKEN=xxxxxxxx           # Windows (session only)
```

The token travels as a query parameter, so the client removes it from error messages
and never writes it to disk. Do not commit it: `.gitignore` excludes `.env` files.

## Usage

```python
from pyentsoe import EntsoeClient

client = EntsoeClient(cache_dir="data/raw/entsoe")

# Hourly (15-minute from late 2025) prices, EUR/MWh, UTC index.
pt = client.day_ahead_prices("PT", "2015-01-01", "2026-01-01")

# Local time instead of UTC.
fr = client.day_ahead_prices("FR", "2024-01-01", "2024-02-01", tz="local")

# Germany across the 2018 bidding-zone split (DE-AT-LU before, DE-LU after).
de = client.day_ahead_prices_spliced("2015-01-01", "2026-01-01")

# Monthly means.
pt_monthly = pt.resample("MS").mean()
```

Area names follow `entsoe-py` (`"DE_LU"`, `"IT_NORD"`, `"IE_SEM"` and so on); see
`pyentsoe.AREAS`. A raw 16-character EIC code also works.

## What the client handles

- **Year limit.** The API serves at most one year per call. Longer ranges are split
  at UTC new years.
- **Omitted points.** Curve type A03 drops a point when its price equals the
  previous one. The parser fills these forward, so the series sits on a full grid.
- **Mixed resolution.** Hourly and 15-minute periods are both parsed; resample to a
  common frequency before comparing zones.
- **Several auction results.** When a document carries more than one classification
  sequence for the same hours, only sequence 1 is kept.
- **Empty periods.** A "no matching data" answer (reason code 999) inside a long
  range is skipped. If the whole range is empty, `NoMatchingDataError` is raised.
- **Retries.** HTTP 429 and 5xx are retried with exponential backoff. A small
  throttle keeps calls below the limit of 400 a minute.

## Development

```bash
uv sync
uv run ruff format --check && uv run ruff check && uv run ty check && uv run pytest -q
```

The tests run offline against canned XML documents.

## License

MIT.
