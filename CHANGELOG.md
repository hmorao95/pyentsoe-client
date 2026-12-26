# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com),
and this project adheres to [Semantic Versioning](https://semver.org).

## [Unreleased]

## [0.5.1] - 2026-12-26

### Fixed

- On Windows, a CSV that `update_csv` wrote could be opened only by the account that
  wrote it, administrators and the system (with Python 3.12.4 or later). It now has
  the access rights of its folder, like the files of `--out` and `to_parquet`. The
  data in the files were right and do not change. A file written before gets these
  rights at its next update that changes a price or adds one; `icacls FILE /reset`
  gives them at once.
- On Windows, `update_csv` never ended in a folder where files may be changed but not
  created. It now raises `PermissionError` at once and leaves the file as it was.

### Changed

- wrapkit 0.11.10 or later is now required; the two corrections above come from it.

## [0.5.0] - 2026-12-26

### Security

- wrapkit 0.11.6 or later is now required; before, any 0.11 version was accepted. A
  snapshot recorded with `WRAPKIT_SNAPSHOT=record` holds every answer, errors
  included. If the service quotes the request in an answer, wrapkit 0.11.0 to 0.11.2
  store the token with it in clear. Versions 0.11.3 to 0.11.5 mask it as it was sent,
  but not in every URL-encoded form, in snapshots and in error messages; that concerns
  only tokens with signs such as `+`, `/` or `=`. No answer of ENTSO-E that quotes the
  token is known. Before sharing a snapshot recorded with an earlier version, search
  its files for your token.

### Fixed

- Prices of an intraday auction could be returned and stored as day-ahead prices.
  For some zones the answer lists the intraday auctions beside the day-ahead one,
  and the client did not look at the contract type of each series. It now returns
  a series only if it is a day-ahead one (`A01`) or names no contract type. ENTSO-E's
  API documentation names two types for this document: `A01` for day-ahead and `A07`
  for intraday. A day with intraday prices only is missing, and a `UserWarning` names
  it.
  Every version up to 0.4.0 has this fault, but ordinary days came out right: in
  the answers looked at (Spain on 1 June and on 26 and 27 November 2026, the Czech
  Republic on 2 December 2026) the day-ahead series comes first and has the same
  quarter-hour steps. It takes a day without its day-ahead series, another order,
  or hourly day-ahead prices beside quarter-hour intraday ones to get a wrong
  price. None of these was seen in an answer for these zones.
  A file that an earlier version filled in that last case has intraday prices at a
  quarter past, half past and a quarter to the hour. An update would correct the price
  on the hour and keep those three, so `update_csv` and `new_observations` refuse the
  file with a `ValueError`. See "Stored files" below.
- A refusal or an outage of the service could pass for "no data". The reason code of
  an empty answer, 999, also came with "The number of instances (365) exceeds the
  allowed maximum (100)" in November 2025 and with "The combination of
  [DOCUMENT_TYPE=A44] is not valid" on 13 January 2026. A year answered like that was
  left out of a long download without a word, and a single year raised
  `NoMatchingDataError` without the service's text. Only the text "no matching data"
  now means no data. Everything else with this code, also without a text, raises
  `EntsoeError` with the service's words, in which the token is masked. In a download
  of several years a warning in the log names the year that failed; nothing is
  returned or written, and the years fetched before it are not kept. See "Stored
  files" below.
- On the command line the month `2024.10` was read as the number 2024.1 and gave
  January. Dates and zones are now taken as typed. `2024.1` is January, and
  `2024-10`, `202410` and `2024` mean what they did. A file made with such a month
  begins or ends in January instead of October: fetch it again.
- A zone given as a code in lower case (`10yfr-rte------c`) was stored like that in
  the `area` column of `tidy=True`. The next update with the code in upper case took
  every row for a new one and stored it twice. Codes are now sent and stored in
  upper case; a code stays a code, and a name stays a name. A file whose `area`
  column still has lower-case codes would get every row twice at its next update, so
  `update_csv` and `new_observations` refuse it with a `ValueError`. This repairs
  it, also when both spellings are in it:

  ```python
  import pandas as pd

  table = pd.read_csv("prices.csv", dtype=str, keep_default_na=False)
  table["area"] = table["area"].str.upper()
  table = table.drop_duplicates(["date", "area"], keep="last")
  table = table.sort_values(["area", "date"])
  table.to_csv("prices.csv", index=False, lineterminator="\n")
  ```

  Where both spellings had a row, fetch that range again with `update_csv`: it
  overwrites a price that was revised in between.
- `--out` wrote straight over an earlier file, so a write that failed halfway left a
  cut file in its place. `--out` and `to_parquet` now write the new file in a folder
  beside the target and move it over the old one once it is complete. The file keeps
  its mode, a link keeps pointing to it, and other Windows accounts can read a
  Parquet file as they can one written directly. A read-only or locked file is
  refused before anything is fetched, and the command line reports a file that cannot
  be written in one line.
  Not corrected here: on Windows, with Python 3.12.4 or later, a CSV that
  `update_csv` keeps can be opened only by the account that wrote it, administrators
  and the system. wrapkit, which writes it, does this up to version 0.11.9. The data
  in the file are right, and `icacls FILE /reset` gives it the rights of its folder
  until the next update.
- A wrapkit snapshot recorded with a token can be replayed without one. The client
  asked for a token first, although a replay sends nothing.
- `start=2025`, a number, was read as 1 January 1970. A whole number now means what
  its text means. A decimal number raises `ValueError`, since 2024.10 is the same
  number as 2024.1.
- `01/11/2026` was read as 11 January, while `25/12/2026` was read as 25 December.
  A day whose figures can be read day first or month first now raises `ValueError`,
  and so do figures without a year in four digits (`26-11-01`, `Nov 26`, `12:00`).
  Days with one reading are accepted as before.

### Changed

- The README says to keep one CSV per bidding zone, or to use `tidy=True` for several
  zones in one file. The default shape does not name the zone, so updating a file
  with a second zone replaces the prices of the first. If that happened, fetch the
  whole range again for the right zone.
- The lock file for development moves to wrapkit 0.11.8.

### Stored files

- **Spain (`ES`), and the Czech Republic by its code `10YCZ-CEPS-----N`.** Check these
  first, because intraday auctions were seen in their answers. Not every zone was
  looked at; answers for Austria, France and Germany-Luxembourg (May 2025) and for the
  Netherlands (2020 to 2024) list none. No file with a wrong price is known. It is
  likely, but not proven, that Spanish files are touched in the last three weeks or so
  before 1 October 2025.
  Before that day the day-ahead prices of both zones were hourly, so a price at a
  quarter past, half past or a quarter to the hour is an intraday price. This prints
  such rows (in a tidy file the column is `date`):

  ```python
  import pandas as pd

  table = pd.read_csv("es.csv")
  times = pd.to_datetime(table["time"], utc=True)
  print(table[(times < "2025-09-30T22:00Z") & (times.dt.minute != 0)])
  ```

  If it prints any, delete the file and fetch the whole range again. From
  1 October 2025 on both auctions have quarter-hour prices and nothing in the file
  tells them apart. To be sure, fetch the range under a new name and compare. An update
  overwrites the prices of the days that have day-ahead ones. It keeps those of a day
  for which the `UserWarning` says that there are none.
- **Files that cover several years**, of any zone: a whole calendar year (UTC)
  missing between two others is the sign of a refusal that was taken for "no data".
  `update_csv` over that year fills it. The refusals on record are older than the
  first version of this package, so such a file is unlikely.

## [0.4.0] - 2026-12-24

### Fixed

- Prices that ENTSO-E publishes in another currency (for example Bulgaria in
  BGN in earlier years) were labelled `EUR/MWh`. The client now reads the
  currency from each time series of the answer. In the tidy shape `unit` says
  `BGN/MWh`, row by row, since one range can hold two currencies. The plain
  series, `parse_prices` and the `time`/`price` files have no unit, so a
  `UserWarning` names the currency when it is not EUR. The numbers themselves
  are unchanged: nothing is converted.
  **Stored tidy files** of zones published in another currency keep the wrong
  unit, because `update_csv` rewrites a row only when its price changes: delete
  them and fetch them again.

### Changed

- `update_csv` runs on wrapkit's shared update, `update_frame`, instead of this
  package's own merge and write. What it adds, keeps and returns is unchanged,
  but:
  - the CSV is written through `wrapkit.io.write_frame` rather than
    `DataFrame.to_csv`, so the same extract has the same bytes on every run and
    operating system (`\n` line endings), and the first run's file is sorted by
    the key like later runs';
  - a stored file with other columns (the tidy shape against the default one)
    raises `wrapkit.incremental.SchemaChangeError`, a `ValueError`, instead of
    the earlier `ValueError` asking whether the file was written in the other
    shape, and the file is left as it was.
- Require wrapkit 0.11 (`wrapkit>=0.11,<0.12`). Nothing changes for users of this package: 0.11 adds a
  shared update engine (`wrapkit.incremental.update_frame`) that a later release may use.
- Require wrapkit 0.10 (`wrapkit>=0.10,<0.11`). Every answer the client
  receives is now recorded with its time and hashes, and the client can record
  and replay snapshots of the raw answers. Files written through
  `wrapkit.io.write_frame` are now the same bytes on every run and operating
  system (CSV with `\n` line endings).

## [0.3.0] - 2026-12-19

The first release on PyPI (`pip install pyentsoe-client`).

### Removed

- **Breaking:** the on-disk response cache is gone. `EntsoeClient` no longer
  takes `cache_dir`, `EntsoeClient.raw` no longer takes `cache_key`, and the
  CLI's global `--cache-dir` flag is removed. Every call now goes to the API;
  a repeated call makes its requests again, still paced by the rate limit
  (wrapkit's `Throttle`). Provider terms restrict storing their content, so
  the wrapper keeps no copy of it on disk. Keep what you need with `--out`,
  `to_parquet` or `update_csv`. A folder you used as `cache_dir` (for example
  `.cache/entsoe` from the old examples) is no longer read and can be deleted
  by hand.

### Changed

- The repository and the distribution are renamed from `entsoe-api` to
  `pyentsoe-client`, as the PyPI name `entsoe-client` is taken. The console
  script is `pyentsoe-client` (was `pyentsoe`), as in the other wrappers; the
  import name `pyentsoe` is unchanged. The User-Agent names `pyentsoe-client`.
- The docs are published to <https://hmorao95.github.io/pyentsoe-client/>
  from `main`, instead of only being built in CI.
- "Data and terms" follows ENTSO-E's current terms (approved 29 March 2023,
  applicable from 1 November 2023) and the October 2023 free reuse list,
  instead of the 2018 terms: the CC BY 4.0 open data (clause 2.5), the use of
  automated tools (clause 3.3) and the clause numbers they now carry.
  Day-ahead prices are still not on the list.
- Every import carries a comment on what the module uses it for, and every
  docstring summary starts with "This module", "This class", "This method" or
  "This function".
- Require wrapkit 0.9 (`wrapkit>=0.9,<0.10`).
- Require wrapkit 0.8 (`wrapkit>=0.8,<0.9`).
- `EntsoeClient` is built on wrapkit's `BaseClient`, which now provides the
  session handling, the User-Agent, the timeout, the throttle, the retry loop
  and the token masking; the hand-written retry loop is gone. The backoff
  (`retry_backoff ** k` seconds, no jitter, a 503's `Retry-After` as the
  shortest wait), the retry WARNING lines, the silent give-up on a
  `Retry-After` over 120 s and the error for a negative `max_retries` are kept
  through wrapkit 0.8's retry hooks. The constructor, `raw`, the data methods,
  the exceptions and their messages, the documented log lines, the rate limit
  and the CLI are unchanged. Small differences:
  - `repr(client)` reads
    `EntsoeClient(base_url='https://web-api.tp.entsoe.eu/api', api_key=set, timeout=120)`
    (it said `token=set` or `token=missing`);
  - the client gains `close()`, `with` support, and `user_agent`, `retries`
    and `connect_timeout` attributes; `session` is a property, still
    assignable;
  - a caller's session that still has requests' default User-Agent
    (`python-requests/x.y`) now sends the package's instead; a caller's
    session with a User-Agent of its own keeps it;
  - with a negative `max_retries` the DEBUG request line is no longer logged
    before the `EntsoeError`;
  - a token shorter than eight characters is masked in error messages only as
    a `securityToken=` value, no longer wherever its characters appear, as in
    the log records.
- The client uses what wrapkit 0.9 adds in place of its own code: the backoff
  is a plain `RetryPolicy` whose `growth` is `retry_backoff` (0.9 accepts one
  below 1), the retry rules are rebuilt for every request by
  `live_retry_policy`, the session the client creates gets the User-Agent
  through `session_user_agent`, and the DEBUG answer line
  (`HTTP 200 in 0.12s, <n> bytes`) is worded by `_describe_answer`, so it is
  no longer logged next to wrapkit's own. Waits, retries, log lines and
  errors are otherwise unchanged. One difference: a `retry_backoff` of 0 or
  less (or NaN) now raises `ValueError` when the client is created, or at the
  next request when it is set later; it used to be accepted, with odd waits
  after the first 1 s (0 s for a `retry_backoff` of 0).
- Require wrapkit 0.7 (`wrapkit>=0.7,<0.8`).
- Require wrapkit 0.6 (`wrapkit>=0.6,<0.7`).
- Moved further towards the standard wrapper layout: the console script now
  targets `pyentsoe.cli:cli`, which runs `main()` and writes UTF-8 when its
  output is piped; `exceptions.py` also re-exports `RateLimitError`; the
  single test file is split into one `test_<module>.py` per module. Public
  imports from `pyentsoe` and the CLI's commands and flags are unchanged.
- **Breaking:** Python 3.12 is now the minimum supported version (3.10
  reached end of life in October 2026); 3.10 and 3.11 users keep the last
  release that supports them. CI runs on 3.12.
- Lock refreshed; soupsieve 4.x (security fixes).
- README: the "License" section is now "Data and terms". The MIT License
  covers the code only. It states ENTSO-E's terms of use (credit the
  Transparency Platform; the Primary Owner of Data's agreement is needed for
  reuse not on ENTSO-E's free reuse list) and what they mean for the
  day-ahead prices this package downloads.
- The client now enforces ENTSO-E's limit of 400 requests a minute per token
  (`pyentsoe.RATE_LIMIT`), with wrapkit's `Throttle`. The throttle runs before
  every attempt, retries included; before, it slept only after a successful
  request. Clients of the same API host share one budget in the process. The
  README has a new "Request limits" section.
- **Behaviour change:** `throttle` is now the least time between two requests
  and cannot turn the throttle off. `throttle=None` or `0` means 0.15 s, the
  limit's spacing (`0` used to mean no pause), and a value below 0.15 s raises
  `RateLimitError` (re-exported from wrapkit). The default, 0.2 s, is
  unchanged.
- **Behaviour change:** HTTP 429 is no longer retried. ENTSO-E bans a token
  that goes over the limit for about 10 minutes, so retrying after a few
  seconds could not work. The client raises the new `EntsoeRateLimitError` (an
  `EntsoeHTTPError`) at once, saying so.
- A numeric `Retry-After` on HTTP 503 is waited out in full (it was ignored);
  one longer than 120 s ends the retries.
- wrapkit is now pinned at
  [v0.3.1](https://github.com/hmorao95/wrapkit/releases/tag/v0.3.1) (was
  v0.2.10), for its `RateLimit`, `Throttle` and `RetryPolicy`.
- Contributor tooling only: `CLAUDE.md` now just points to `AGENTS.md`, which
  gains "Writing for human readers" and "Code review" sections; an
  `.editorconfig` and a pull-request template are added. The pre-commit hooks
  are pinned to commit SHAs and also validate `pyproject.toml`, check `uv.lock`
  and lint the workflows (zizmor, actionlint, check-github-workflows).

### Security

- Requires wrapkit 0.5 from PyPI (was v0.3.1, installed from GitHub by tag),
  which carries wrapkit 0.4.1's security fixes. An unexpected CLI error
  printed its traceback, with the `securityToken` in a request URL, in clear;
  it is now masked and exits 1. A token logged by a child logger reached the
  console and `--log-file` unmasked. (Its third fix, Excel formulas stored
  as text, does not apply: `pyentsoe` writes no Excel.)
- The workflows pin every action to a commit SHA, check out without keeping
  the token, and run with read-only permissions unless a job needs more.
  Dependabot waits seven days before proposing a new release.

## [0.2.4] - 2026-12-01

### Changed

- wrapkit is now pinned at
  [v0.2.10](https://github.com/hmorao95/wrapkit/releases/tag/v0.2.10) (was
  v0.2.9). Its one fix, a cached answer dated ahead of the clock now counts as
  expired, is in wrapkit's `DiskCache`, which pyentsoe does not use (it keeps
  its own cache), so nothing changes here.

### Fixed

- Area names and EIC codes now match in any case: `de_lu` works like `DE_LU`
  (it raised `KeyError`), `de_spliced` selects the spliced German series, and
  the tidy `area` column holds the canonical name whatever the spelling.
- `start` now takes the same period labels as `end`: `start="202406"` is the
  start of June 2024 instead of a `DateParseError`, matching
  `end="202406"`.
- `update_csv` and `new_observations` treat a zero-byte or blank existing CSV
  as no existing data instead of raising `EmptyDataError`, as wrapkit's
  `read_existing` does.

## [0.2.3] - 2026-11-18

### Security

- wrapkit is now pinned at
  [v0.2.9](https://github.com/hmorao95/wrapkit/releases/tag/v0.2.9) (was
  v0.2.6), which brings these fixes:
  - The token is now also masked in records from `urllib3.connection` and
    `urllib3.poolmanager`. The token travels in the query string, and
    urllib3 logs the full request URL at WARNING when a response's headers
    fail to parse (and at INFO when it follows a redirect). Those loggers
    were not covered, so a script or notebook with root log handlers could
    log the token in clear.
  - The CLI's one-line error message is masked by wrapkit too. pyentsoe
    already masks the token in its error messages, so this is a second
    layer; the output is unchanged.
  - Also from v0.2.7 and v0.2.8:
    - Month bounds written `2024-6`, `06/2024`, `Jun 2024` or `2024.06` now
      cover the whole month; as an `end` they used to stop at the month's
      first day.
    - The SDMX month spelling `2024-M06` now means June 2024. It was read as
      1 January 2024, so an `end` bound kept only that day.
    - With `--log-file`, the traceback of a failed command now has the same
      secrets masked as the log lines. It used to show them: an error that
      quotes the request URL carried the token.
    - `--out ./data.csv` now writes to the current directory, as a path with
      a folder should; it used to land in `outputs/data.csv`.

  wrapkit's cache-write fix does not apply: pyentsoe keeps its own cache.

## [0.2.2] - 2026-11-04

### Changed

- wrapkit is now pinned at v0.2.6 (was v0.2.1). Its fixes since then are in
  parts this package does not use, so nothing changes here.

### Fixed

- With `cache_dir` set, the newest data never arrived: the cache never
  expires and is keyed on the request chunk, so daily `update_csv` runs kept
  re-reading the first, incomplete answer for the current year. A chunk that
  ended less than a week ago (or ends in the future) is now always fetched
  again and never cached. A cache entry that an earlier version saved while
  its chunk was still recent is fetched again once. Older chunks stay
  cached as before.
- A document that holds both a 15-minute and an hourly price series for
  the same time could give a quarter-hour price the hourly series' value:
  at each shared `:00` timestamp the parser picked whichever point a sort
  happened to put first. The finer series' own price is now always kept at
  a shared timestamp, and the hourly price only fills hours the finer
  series does not cover. Documents with a single resolution parse as before.

## [0.2.1] - 2026-11-03

### Changed

- `.gitignore` now also ignores LaTeX build files (`*.aux`, `*.log`,
  `*.synctex.gz`, `*.fdb_latexmk` and the like) and Jupyter checkpoints
  (`.ipynb_checkpoints/`). No change to the package.

## [0.2.0] - 2026-11-03

### Changed

- wrapkit pin moved from v0.1.0 to [v0.2.1](https://github.com/hmorao95/wrapkit/releases/tag/v0.2.1):
  log lines mask registered secrets longest first, so a secret that
  contains another is never masked in pieces. No other change here.
- The shared plumbing now comes from
  [`wrapkit`](https://github.com/hmorao95/wrapkit) v0.1.0, a new runtime
  dependency installed from GitHub by tag: logging, token redaction, the CLI
  runner, the tidy shape, polars conversion, Parquet writing and the
  end-of-period rule. `fire` and `colorlog` arrive through it, and the pandas
  floor is now 2.2. The public API, outputs and messages are unchanged.
- `--tidy` now works before the command as well as after it.
- An `end` written as `202306` now means June 2023, like `2023-06`.
- `pre-commit` is no longer a dev dependency: run the hooks with
  `uvx pre-commit` (for example `uvx pre-commit install`). This drops
  `virtualenv` and `filelock` from `uv.lock`; filelock has no patched release
  for Python 3.10.

## [0.1.0] - 2026-11-01

### Added

- Documentation site (Sphinx + PyData theme + MyST) under `docs/`: installation,
  usage guide, API reference from the docstrings, glossary and the changelog.
  `.github/workflows/docs.yml` builds it on pushes to `main`, pull requests and
  manual runs with warnings as errors and uploads the HTML as the `docs-html`
  artifact; it is not deployed. A `docs` dependency group provides Sphinx, the
  theme and MyST.
- Opt-in tidy output: `tidy=True` on `day_ahead_prices` and
  `day_ahead_prices_spliced` returns a long DataFrame with the columns `date`
  (UTC, tz-naive), `area`, `value` and `unit` (`EUR/MWh`). The default series
  is unchanged. CLI flag `--tidy`.
- Opt-in polars output: `as_polars=True` returns a `polars.DataFrame`; polars is
  an optional extra (`entsoe-api[polars]`).
- `EntsoeClient.update_csv` and `EntsoeClient.new_observations`: incremental
  CSV updates that upsert new and revised prices (default or tidy shape); CLI
  command `update-csv`.
- `EntsoeClient.to_parquet` and a `to-parquet` CLI command; `--out` also writes
  `.parquet`. `pyarrow` is now a runtime dependency.
- Logging: the library now logs to the `pyentsoe` logger (silent by default via
  a `NullHandler`). Requests, HTTP status and timing, cache hits, throttle
  sleeps and each yearly chunk are logged at DEBUG, retries at WARNING, and a
  summary per fetch and per CLI file write at INFO.
- CLI flags `--log-level` (colored console output on stderr, via `colorlog`) and
  `--log-file` (appends a full DEBUG log with timestamps), accepted with any
  command. On a failed command the traceback goes to the log.
- The token is masked as `***` in log records from the `pyentsoe` and
  `urllib3.connectionpool` loggers.
- A python-fire command-line interface: the `pyentsoe` console script and
  `python -m pyentsoe`, with `areas`, `day-ahead-prices` and
  `day-ahead-prices-spliced` subcommands. `--out` writes CSV or JSON (a bare
  filename goes under `outputs/`). The token is read only from
  `ENTSOE_API_TOKEN`, never from a flag.
- `pyentsoe.main` (the CLI entry point) is re-exported from the package.
- `pyentsoe.parse.parse_xml`, the single place XML responses are parsed.
- `py.typed`, so type checkers use the package's annotations.
- `CHANGELOG.md`, `CITATION.cff`, `AGENTS.md`, `CLAUDE.md` and a pre-commit
  configuration.
- A publish workflow (`publish.yml`) that builds with uv and checks that the
  release tag, `pyproject.toml` and `CITATION.cff` versions agree.
- Tests for the CLI, retries, HTTP 400 bodies, time zones, the module entry
  point and version consistency (pyproject, CITATION, README, `__version__`).

### Changed

- The repository was renamed from `pyentsoe` to `entsoe-api`, and the
  distribution from `pyentsoe` to `entsoe-api`. The import name and the CLI
  command are still `pyentsoe`. GitHub redirects the old URLs.
- The package moved from `pyentsoe/` to `src/pyentsoe/`; the import name is
  still `pyentsoe` and every public name is unchanged.
- The build backend is now hatchling (was setuptools).
- `fire` is a new runtime dependency (for the CLI; imported lazily).
- The quality gate now matches `eia-api`: the full ruff rule set (preview, Google
  docstrings), codespell, deptry, interrogate (95% docstring coverage), strict
  mypy and ty, and pytest with coverage. CI runs all of them on Python 3.10.
- Docstrings are now Google style throughout, and every module uses absolute
  imports.
- `EntsoeClient` now rejects a `base_url` that is not `http` or `https` with a
  `ValueError` (other schemes never worked against the API).
- CI fails when test coverage drops below 97%: `fail_under = 97` in
  `[tool.coverage.report]`, which `uv run pytest` enforces (coverage was
  99.81% when the threshold was set).
- HTTP now goes through `requests` instead of `urllib.request`, the same stack
  as the author's other API wrappers. `requests` is a new runtime dependency.
  The public API, return types, exceptions, error messages, retries and
  backoff, throttle, cache and log lines are unchanged.
  - `EntsoeClient(session=...)` takes a pre-configured `requests.Session`
    (proxies, adapters, pooling), used exactly as passed. Otherwise the client
    creates one that sends `User-Agent: entsoe-api
    (+https://github.com/hmorao95/pyentsoe-client)`; before, urllib's default
    `Python-urllib/3.x` was sent.
  - Retries now cover `requests` connection errors, timeouts (including read
    timeouts) and truncated bodies; any other `requests` failure is an
    `EntsoeError` without a retry, with the token removed.
  - urllib3, which `requests` uses, logs every request URL (query string
    included) at `DEBUG`. The token-masking filter now also sits on
    `urllib3.util.retry`, next to `urllib3.connectionpool` and `pyentsoe`.

### Fixed

- An `end` given as a year, quarter or month now covers that whole period
  (start and end are inclusive periods): `day_ahead_prices("PT", "2023",
  "2023")` and `pyentsoe day-ahead-prices PT 2023 2023` return all of 2023
  instead of failing with "end must be after start", and `end="2023-06"` runs
  through 2023-06-30 (the exclusive upper bound is the start of the next
  period). A date or timestamp `end` is still the exclusive upper instant.
  This applies to every method that takes `start`/`end`, including the spliced
  German series, the file writers and the CLI.

[Unreleased]: https://github.com/hmorao95/pyentsoe-client/compare/v0.5.1...HEAD
[0.5.1]: https://github.com/hmorao95/pyentsoe-client/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/hmorao95/pyentsoe-client/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/hmorao95/pyentsoe-client/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/hmorao95/pyentsoe-client/compare/v0.2.4...v0.3.0
[0.2.4]: https://github.com/hmorao95/pyentsoe-client/compare/v0.2.3...v0.2.4
[0.2.3]: https://github.com/hmorao95/pyentsoe-client/compare/v0.2.2...v0.2.3
[0.2.2]: https://github.com/hmorao95/pyentsoe-client/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/hmorao95/pyentsoe-client/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/hmorao95/pyentsoe-client/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/hmorao95/pyentsoe-client/releases/tag/v0.1.0
