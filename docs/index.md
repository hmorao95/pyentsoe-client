# entsoe-api

A small Python client for the
[ENTSO-E Transparency Platform](https://transparency.entsoe.eu/) API that
returns European day-ahead electricity prices by bidding zone as pandas series
(import name `pyentsoe`). The API answers in XML, serves at most one year per
call and has a few format quirks; the client splits long ranges at UTC new
years, fills the points curve type A03 omits, parses hourly and 15-minute
periods, keeps only the first classification sequence, skips empty periods,
splices the German zone across its 2018 split, retries HTTP 5xx with
exponential backoff, enforces the limit of 400 requests a minute and can cache raw responses
on disk. Opt-in tidy and polars output, Parquet export, incremental CSV updates
and a [python-fire](https://github.com/google/python-fire) command-line
interface come on top.

```python
from pyentsoe import EntsoeClient

client = EntsoeClient(cache_dir="data/raw/entsoe")  # reads ENTSOE_API_TOKEN
pt = client.day_ahead_prices("PT", "2024-01-01", "2025-01-01")  # EUR/MWh, UTC index
de = client.day_ahead_prices_spliced("2015-01-01", "2026-01-01")
```

```{toctree}
:maxdepth: 2
:caption: Guide

installation
usage
```

```{toctree}
:maxdepth: 2
:caption: Reference

api
glossary
changelog
```
