# Usage

## Day-ahead prices

{py:meth}`~pyentsoe.EntsoeClient.day_ahead_prices` returns a zone's day-ahead
prices (EUR/MWh for most zones) as a pandas series with a UTC index;
{py:meth}`~pyentsoe.EntsoeClient.day_ahead_prices_spliced` joins the German
zones across the 2018 bidding-zone split.

```python
from pyentsoe import EntsoeClient

client = EntsoeClient()  # reads ENTSOE_API_TOKEN

# Hourly (15-minute from late 2025) prices, EUR/MWh, UTC index.
pt = client.day_ahead_prices("PT", "2015-01-01", "2026-01-01")

# Local time instead of UTC.
fr = client.day_ahead_prices("FR", "2024-01-01", "2024-02-01", tz="local")

# Germany across the 2018 bidding-zone split (DE-AT-LU before, DE-LU after).
de = client.day_ahead_prices_spliced("2015-01-01", "2026-01-01")

# Monthly means.
pt_monthly = pt.resample("MS").mean()
```

Prices are per MWh in the currency ENTSO-E published them in. That is EUR for
most zones, but some zones were published in their own currency for some years,
such as Bulgaria in BGN. The client does not convert them. The plain series (and
the `time`/`price` files) carries no unit, so a `UserWarning` names the currency
when it is not EUR; `tidy=True` gives the unit of each row.

Area names follow `entsoe-py` (`"DE_LU"`, `"IT_NORD"`, `"IE_SEM"` and so on); see
{py:data}`pyentsoe.AREAS` and {py:func}`pyentsoe.lookup`. A raw 16-character
EIC code also works. A runnable script is in `examples/quickstart.py` in the
repository.

## What the client handles

- **Year limit.** Longer ranges are split at UTC new years.
- **Omitted points.** Curve type A03 drops a point when its price equals the
  previous one. The parser fills these forward, so the series sits on a full grid.
- **Mixed resolution.** Hourly and 15-minute periods are both parsed; resample to
  a common frequency before comparing zones.
- **Several auction results.** When a document carries more than one
  classification sequence for the same hours, only sequence 1 is kept.
- **Intraday auctions.** For some zones, such as Spain, the same document lists
  the intraday auctions. Only day-ahead prices are returned. A day with intraday
  prices only is missing, and a `UserWarning` names it.
- **Empty periods.** A year for which the service answers "no matching data" is
  skipped. If the whole range is empty, {py:class}`~pyentsoe.NoMatchingDataError` is raised.
- **Refusals.** The service uses the reason code of an empty answer, 999, also for
  refusals (such as too many series) and during outages. These raise {py:class}`~pyentsoe.EntsoeError`
  with the service's text. An error in one year stops the whole download: nothing
  is returned or written, and the years fetched before it have to be fetched again,
  at one request a year. With `update_csv` you can go year by year instead: each
  call keeps what it fetched.
- **German zone split.** `day_ahead_prices_spliced` joins DE-AT-LU (before
  2018-10-01) and DE-LU (after) into one German series.

## Retries and throttling

HTTP 5xx and network errors are retried with exponential backoff, and a throttle
keeps calls below the limit of 400 a minute (see "Request limits" below). The
knobs are keyword arguments of {py:class}`~pyentsoe.EntsoeClient`:
`max_retries`, `retry_backoff`, `throttle` and `timeout`. Nothing is cached on
disk: every call asks the API. Save what you need with `--out`, `to_parquet` or
`update_csv`.

## Request limits

ENTSO-E allows 400 requests a minute per API token
([API Rate Limit Part 1](https://transparencyplatform.zendesk.com/hc/en-us/articles/12783148966036), read 5 December 2026). A token that goes over
it is banned for about 10 minutes.

The client enforces the limit: before every request, retries included, it
waits so that at least 0.15 s separate two requests. The default `throttle` of
0.2 s is slower still. Clients in one process that call the same API host
share one budget, across instances and threads.

- Slow down with a larger `throttle`, e.g. `EntsoeClient(throttle=1.0)`.
- A `throttle` below 0.15 s raises {py:class}`~pyentsoe.RateLimitError` (from wrapkit, a
  `ValueError`). `throttle=None` or `0` means 0.15 s; it no longer turns the
  throttle off.
- HTTP 429 means the token is already banned. The client does not retry it and
  raises {py:class}`~pyentsoe.EntsoeRateLimitError` at once; wait about 10 minutes.
- A numeric `Retry-After` on a 503 is waited out in full; one longer than
  120 s ends the retries.
- ENTSO-E sets no daily quota, so the client never raises `QuotaExhausted`.
- The limit counts per token, not per process. Separate processes, or machines,
  that use the same token are not coordinated: keep their total below 400 a
  minute.

## Tidy output

`tidy=True` (opt-in; the default series is unchanged) returns a long DataFrame
with exactly the columns `date`, `area`, `value` and `unit`, the same shape as
the author's other API wrappers, so extracts can be stacked:

```python
tidy = client.day_ahead_prices("PT", "2024-01-01", "2024-02-01", tidy=True)
```

`date` is the start of each delivery period in **UTC, without a time zone**
(the tz-aware index is converted to UTC and the zone dropped; `tz` is ignored in
this shape). `area` is the zone name or EIC code you passed (`DE_LU` for the
spliced German series), `value` is float64 and `unit` is `EUR/MWh`, or another
currency per MWh for prices published in it (`BGN/MWh`).

## Polars

`as_polars=True` returns a `polars.DataFrame` (with `tidy=True` too). polars is
an optional extra: `pip install "pyentsoe-client[polars]"`
(or `uv add "pyentsoe-client[polars]"`). Without `tidy` the polars frame has the
columns `time` and `price`.

## Incremental updates

{py:meth}`~pyentsoe.EntsoeClient.update_csv` keeps a CSV current: the first run
writes the full extract, later runs fetch the range again and upsert on the row
key (the timestamp, plus `area` in the tidy shape). Revised prices are
overwritten, new hours appended, and rows outside the fetched range kept. It
returns only the new or revised rows, and leaves the file untouched when nothing
changed. The update is wrapkit's `update_frame`, so the file is sorted by the
key and has the same bytes on every run. Use the same `tidy` setting on every
run: a file of the other shape raises `wrapkit.incremental.SchemaChangeError`.
{py:meth}`~pyentsoe.EntsoeClient.new_observations` is the file-free version: it
compares a DataFrame (or CSV path) with a fresh pull.

Keep one file per bidding zone in the default shape, or use `tidy=True` for several
zones in one file. The default shape does not name the zone, so the prices of a
second one replace those of the first.

```python
client.update_csv("pt.csv", "PT", "2024-01-01", "2026-01-01")
client.update_csv("pt_tidy.csv", "PT", "2024-01-01", "2026-01-01", tidy=True)
delta = client.new_observations("pt.csv", "PT", "2025-01-01", "2026-01-01")
```

Pass `"DE_SPLICED"` as the area to any of the file methods for the spliced
German series.

## Parquet

```python
client.to_parquet("pt.parquet", "PT", "2024-01-01", "2025-01-01")  # time, price
client.to_parquet("pt_tidy.parquet", "PT", "2024-01-01", "2025-01-01", tidy=True)
```

An existing file is replaced once the new one is complete, so a failed write leaves
it as it was. The same holds for `--out` on the command line.

## Command line

```bash
uv run pyentsoe-client areas
uv run pyentsoe-client day-ahead-prices PT 2024-03-01 2024-04-01
uv run pyentsoe-client day-ahead-prices FR 2024-01-01 2024-02-01 --tz local --out fr.csv
uv run pyentsoe-client day-ahead-prices-spliced 2015-01-01 2026-01-01 --out de.json
uv run pyentsoe-client day-ahead-prices PT 2024-01-01 2024-02-01 --tidy --out pt.parquet
uv run pyentsoe-client to-parquet pt.parquet PT 2024-01-01 2025-01-01 --tidy
uv run pyentsoe-client update-csv pt.csv PT 2024-01-01 2026-01-01
uv run python -m pyentsoe --help
```

A bare output filename is written under `outputs/`; `.json` writes JSON,
`.parquet` Parquet, any other suffix CSV. `--tidy` switches any data command to
the tidy columns. The command line reads the token only from `ENTSOE_API_TOKEN`,
so it never ends up in your shell history.

## Logging

The library logs to the `pyentsoe` logger and stays silent until you attach a
handler. Requests (parameters only), HTTP status and timing,
throttle sleeps and each yearly chunk go out at `DEBUG`; retries at `WARNING`;
one summary line per fetch (and per file the CLI writes) at `INFO`. The token is
never logged: it is left out of the package's own lines, and any
`securityToken=` value or registered token that reaches the package's loggers
is masked as `***`.

```python
import logging

logging.basicConfig(format="%(asctime)s %(name)s %(levelname)s %(message)s")
logging.getLogger("pyentsoe").setLevel(logging.INFO)
```

On the command line, two flags work with any command (before or after it):

```bash
# Colored log lines on stderr; stdout keeps only the command's output
uv run pyentsoe-client day-ahead-prices PT 2024-03-01 2024-04-01 --log-level info

# Also append a full DEBUG log with timestamps (bare names go to outputs/)
uv run pyentsoe-client --log-file entsoe.log day-ahead-prices-spliced 2015-01-01 2026-01-01 --out de.csv
```

`--log-level` takes `debug`, `info`, `warning` (the default, which keeps the
CLI quiet) or `error`. When a command fails, the short error is printed as before
and the full traceback goes to the log (visible with `--log-level debug`, always
kept in `--log-file`).

## Errors

Every error derives from {py:class}`~pyentsoe.EntsoeError`:
{py:class}`~pyentsoe.EntsoeAuthError` when the token is missing or rejected,
{py:class}`~pyentsoe.EntsoeHTTPError` when an HTTP error survives the retries,
{py:class}`~pyentsoe.EntsoeRateLimitError` (an `EntsoeHTTPError`) on HTTP 429,
and {py:class}`~pyentsoe.NoMatchingDataError` when the API has no data for the
whole query.
