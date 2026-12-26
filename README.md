# pyentsoe-client
*This project is independent and not affiliated with or endorsed by ENTSO-E.*
*It was built to make research data extraction from ENTSO-E less burdensome and more reproducible: every request is rate-limited, logged and recorded with its provenance.*

[![GitHub release](https://img.shields.io/github/v/release/hmorao95/pyentsoe-client)](https://github.com/hmorao95/pyentsoe-client/releases)
[![CI](https://github.com/hmorao95/pyentsoe-client/actions/workflows/ci.yml/badge.svg)](https://github.com/hmorao95/pyentsoe-client/actions/workflows/ci.yml)
[![Docs](https://github.com/hmorao95/pyentsoe-client/actions/workflows/docs.yml/badge.svg)](https://github.com/hmorao95/pyentsoe-client/actions/workflows/docs.yml)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![Checked with mypy](https://img.shields.io/badge/mypy-checked-2a6db2.svg)](https://mypy-lang.org/)
[![pre-commit](https://img.shields.io/badge/pre--commit-enabled-brightgreen?logo=pre-commit)](https://github.com/pre-commit/pre-commit)
[![zizmor](https://img.shields.io/badge/%F0%9F%8C%88-zizmor-white?labelColor=white)](https://zizmor.sh/)
[![Keep a Changelog](https://img.shields.io/badge/changelog-Keep%20a%20Changelog-orange.svg)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

A small Python client for the ENTSO-E Transparency Platform API that returns
European day-ahead electricity prices by bidding zone as pandas series.

The [ENTSO-E Transparency Platform](https://transparency.entsoe.eu/) publishes
market and system data for the European electricity network. Its REST API
(`https://web-api.tp.entsoe.eu/api`) answers in XML, serves at most one year per
call and has a few format quirks. This client handles them:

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
  skipped. If the whole range is empty, `NoMatchingDataError` is raised.
- **Refusals.** The service uses the reason code of an empty answer, 999, also for
  refusals (such as too many series) and during outages. These raise `EntsoeError`
  with the service's text. An error in one year stops the whole download: nothing
  is returned or written, and the years fetched before it have to be fetched again,
  at one request a year. With `update_csv` you can go year by year instead: each
  call keeps what it fetched.
- **German zone split.** `day_ahead_prices_spliced` joins DE-AT-LU (before
  2018-10-01) and DE-LU (after) into one German series.
- **Retries and throttling.** HTTP 5xx and network errors are retried with
  exponential backoff, and a throttle keeps calls below the limit of 400 a
  minute (see [Request limits](#request-limits)). Nothing is cached: every call
  asks the API.

You need a free personal token. Register on the Transparency Platform, then
email `transparency@entsoe.eu` with the subject "Restful API access". The client
reads the token from the `ENTSOE_API_TOKEN` environment variable or a
constructor argument. The API carries the token as a query parameter, so the
client removes it from every error message. It is never written to disk. A client
that replays a wrapkit snapshot (`WRAPKIT_SNAPSHOT=replay`) sends nothing and needs no
token.

## Installation

```bash
pip install pyentsoe-client      # or: uv add pyentsoe-client
```

To work on a clone, you need [git](https://git-scm.com/downloads) and
[uv](https://docs.astral.sh/uv/):

```bash
git clone https://github.com/hmorao95/pyentsoe-client.git
cd pyentsoe-client
uv sync
```

Set your token for the session.

PowerShell:

```powershell
$env:ENTSOE_API_TOKEN = "your-token"
```

macOS or Linux:

```bash
export ENTSOE_API_TOKEN="your-token"
```

Do not commit it: `.gitignore` excludes `.env` files.

## Usage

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
`pyentsoe.AREAS`. A raw 16-character EIC code also works. A runnable script is in
[`examples/quickstart.py`](examples/quickstart.py).

### Date ranges

`start` and `end` are read as UTC when they carry no time zone. A date or
timestamp `end` is exclusive: `("2024-01-01", "2024-02-01")` is all of January.
An `end` given as a year, quarter or month covers that whole period, so
`("2023", "2023")` is all of 2023, `("2024-01", "2024-03")` runs through
2024-03-31 and `("2024", "2024-Q2")` through 2024-06-30. A `start` at that
precision begins on the period's first day. A whole number is read like its text:
`2025` is the year. A day that can be read day first or month first
(`"01/11/2026"`), one without a four-digit year and a decimal number raise
`ValueError`.

```python
y2023 = client.day_ahead_prices("PT", "2023", "2023")  # 2023-01-01 to 2023-12-31
```

### Tidy output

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

### Polars

`as_polars=True` returns a `polars.DataFrame` (with `tidy=True` too). polars is
an optional extra: `pip install "pyentsoe-client[polars]"`
(or `uv add "pyentsoe-client[polars]"`). Without `tidy` the polars frame has the
columns `time` and `price`.

### Incremental updates

`update_csv` keeps a CSV current: the first run writes the full extract, later
runs fetch the range again and upsert on the row key (the timestamp, plus `area`
in the tidy shape). Revised prices are overwritten, new hours appended, and rows
outside the fetched range kept. It returns only the new or revised rows, and
leaves the file untouched when nothing changed. The update is wrapkit's
`update_frame`, so the file is sorted by the key and has the same bytes on every
run. Use the same `tidy` setting on every run: a file of the other shape raises
`wrapkit.incremental.SchemaChangeError`. `new_observations` is the file-free
version: it compares a DataFrame (or CSV path) with a fresh pull.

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

### Parquet

```python
client.to_parquet("pt.parquet", "PT", "2024-01-01", "2025-01-01")  # time, price
client.to_parquet("pt_tidy.parquet", "PT", "2024-01-01", "2025-01-01", tidy=True)
```

An existing file is replaced once the new one is complete, so a failed write leaves
it as it was. The same holds for `--out` on the command line.

## Request limits

ENTSO-E allows 400 requests a minute per API token
([API Rate Limit Part 1](https://transparencyplatform.zendesk.com/hc/en-us/articles/12783148966036), read 5 December 2026). A token that goes over
it is banned for about 10 minutes.

The client enforces the limit: before every request, retries included, it
waits so that at least 0.15 s separate two requests. The default `throttle` of
0.2 s is slower still. Clients in one process that call the same API host
share one budget, across instances and threads.

- Slow down with a larger `throttle`, e.g. `EntsoeClient(throttle=1.0)`.
- A `throttle` below 0.15 s raises `RateLimitError` (from wrapkit, a
  `ValueError`). `throttle=None` or `0` means 0.15 s; it no longer turns the
  throttle off.
- HTTP 429 means the token is already banned. The client does not retry it and
  raises `EntsoeRateLimitError` at once; wait about 10 minutes.
- A numeric `Retry-After` on a 503 is waited out in full; one longer than
  120 s ends the retries.
- ENTSO-E sets no daily quota, so the client never raises `QuotaExhausted`.
- The limit counts per token, not per process. Separate processes, or machines,
  that use the same token are not coordinated: keep their total below 400 a
  minute.

## Command line

```bash
uv run pyentsoe-client areas
uv run pyentsoe-client day-ahead-prices PT 2024-03-01 2024-04-01
uv run pyentsoe-client day-ahead-prices PT 2023 2023 --out pt2023.csv  # all of 2023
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
`securityToken=` value or registered token that reaches the `pyentsoe`,
`urllib3.connectionpool` or `urllib3.util.retry` loggers is masked as `***`
(urllib3, which `requests` uses, logs every request URL at `DEBUG`).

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

## Documentation

A Sphinx documentation site lives under `docs/`: installation, a usage guide,
the API reference generated from the docstrings, a glossary and the changelog.
CI builds it on every push and pull request
([Docs workflow](https://github.com/hmorao95/pyentsoe-client/actions/workflows/docs.yml),
warnings are errors) and publishes it to
<https://hmorao95.github.io/pyentsoe-client/> from `main`. To build it locally:

```bash
uv sync --group docs
uv run sphinx-build -W --keep-going -b html docs docs/_build/html
```

then open `docs/_build/html/index.html`.

## Layout

<!-- docs-layout-start -->

The package follows the [layout shared by every wrapkit-based
wrapper](https://github.com/hmorao95/wrapkit#wrapper-layout): `client.py` is
the only module that makes HTTP requests and `cli.py` holds the command line
and its entry point `pyentsoe.cli:cli`.

```text
src/pyentsoe/
  __init__.py         Public package interface for `pyentsoe`.
  __main__.py         Run the command-line interface as `python -m pyentsoe`.
  _frames.py          Private helpers for the opt-in outputs and the
                      incremental CSV updates.
  areas.py            Bidding-zone codes (EIC) for the ENTSO-E Transparency
                      Platform.
  cli.py              Command-line interface for `pyentsoe`, built with
                      python-fire.
  client.py           A small client for the ENTSO-E Transparency Platform REST
                      API.
  exceptions.py       Exceptions raised by pyentsoe.
  parse.py            Parse ENTSO-E XML market documents into pandas objects.
tests/
  conftest.py         Shared pytest fixtures: the network mock, fake APIs, CLI
                      facade and logger cleanup.
  fakes.py            Canned ENTSO-E answers for the offline tests.
  test_areas.py       Tests for `pyentsoe.areas`.
  test_cli.py         Tests for `pyentsoe.cli`; the network is faked
                      throughout.
  test_client.py      Tests for `pyentsoe.client`; the network is faked
                      throughout.
  test_exceptions.py  Tests for `pyentsoe.exceptions`.
  test_frames.py      Tests for `pyentsoe._frames`: tidy output, polars,
                      Parquet and incremental updates.
  test_init.py        Tests for the package interface: exports and versions.
  test_main.py        Tests for `python -m pyentsoe`.
  test_parse.py       Tests for `pyentsoe.parse`; no network.
docs/                 Sphinx site.
```

<!-- docs-layout-end -->

## Development

See [AGENTS.md](AGENTS.md) for the quality gate (ruff, codespell, deptry,
interrogate, strict mypy, ty and pytest), which CI runs on every push. The tests
intercept `requests` with [`responses`](https://github.com/getsentry/responses)
and serve canned XML documents; they never call the API.

## Citation

If you use this package, please cite it (see [CITATION.cff](CITATION.cff)):

> Morão, H. (2026). *pyentsoe-client* (version 0.4.0). https://github.com/hmorao95/pyentsoe-client

Please also credit the data source: "ENTSO-E Transparency Platform".

## Data and terms

The MIT License covers this code only, not the data.

Data: ENTSO-E Transparency Platform (https://transparency.entsoe.eu/), under
its General Terms and Conditions of Use. The platform's
[legal terms page](https://transparencyplatform.zendesk.com/hc/en-us/articles/40921911218961-Legal-Terms-and-Conditions)
holds the current terms and the List of Data Available for Free Reuse. The
version read here was approved on 29 March 2023 and applies from 1 November
2023; the list was last modified on 18 October 2023 (both read 19 December
2026). ENTSO-E may revise the terms at any time, and continued use means
accepting the revision (clause 5.11). They say:

- Use the data in good faith, name the ENTSO-E Transparency Platform as the
  source, and do not use the ENTSO-E name in a way that suggests sponsorship
  or endorsement (clause 3.1).
- ENTSO-E owns the platform, its database and its compilations; the data
  itself may be under the copyright of the Primary Owner of Data, the body
  that submits it (for day-ahead prices, the power exchanges) (clause 5.1).
  Reuse that could prejudice that right needs the owner's prior agreement
  (clause 3.1).
- The data on the free reuse list is open under CC BY 4.0 (clause 2.5): it
  may be copied, redistributed and adapted with credit and without the
  owner's agreement. Check the list before each reuse (clause 3.1).
- The web pages are designed for human access, not robots; for automated
  tools ENTSO-E offers a machine-to-machine interface, and it may add
  technical limits to protect the platform (clause 3.3). Use that damages its normal operation or gets around its
  security is prohibited (clause 5.3), and ENTSO-E may suspend access for a
  breach that disturbs it (clause 5.7).

This package uses the REST API with your own token, paced by a request limit
(see [Request limits](#request-limits)), and keeps no copy of the answers on
disk. Day-ahead prices (Transparency Regulation art. 12.1.d) are the only
data it downloads, and they are not on the October 2023 free reuse list:
share or commit downloaded prices only with the power exchange's agreement.

The test suite uses made-up XML documents, not ENTSO-E data.

This project is independent and not affiliated with or endorsed by ENTSO-E.
