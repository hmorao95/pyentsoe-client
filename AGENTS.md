# Agent guide

Instructions for AI coding agents working in this repository. Human contributors
may find it useful too.

## What this is

`entsoe-api` (import name `pyentsoe`) is a small, typed Python client for the
ENTSO-E Transparency Platform REST API (`https://web-api.tp.entsoe.eu/api`).
It authenticates with a personal token and returns European day-ahead
electricity prices by bidding zone as pandas series: yearly request chunks, XML
parsing with A03 forward-fill, 15-minute and hourly resolution, a German series
spliced across the 2018 zone split, retries with backoff, and a python-fire CLI.
It follows the conventions of [`eia-api`](https://github.com/hmorao95/eia-api).

Layout:

- `src/pyentsoe/`: the package.
  - `client.py`: `EntsoeClient` (requests, retries, day-ahead prices).
  - `parse.py`: XML parsing (`parse_prices`, acknowledgements, resolutions).
  - `areas.py`: bidding-zone names and EIC codes (`AREAS`, `lookup`).
  - `_frames.py`: private helpers for the tidy/polars outputs, Parquet and
    the incremental CSV updates (`update_csv`, `new_observations`). The
    incremental helpers are the wrapper's own: they compare the tz-aware
    `time` key in UTC.
  - `exceptions.py`: the `EntsoeError` hierarchy.
  - `cli.py`: the fire CLI (`_Cli`, `main`) and `cli()`, the console-script
    target.
  - `__init__.py` re-exports the public API and defines `__version__`;
    `__main__.py` enables `python -m pyentsoe`.
- `tests/`: offline pytest suite (no API calls): one `test_<module>.py` per
  module, the canned XML and fake-API helpers in `fakes.py`, shared fixtures
  in `conftest.py`.
- `examples/`: runnable scripts; linted and type-checked like the package.
- `outputs/`: default destination for CLI extracts (gitignored).

Shared plumbing comes from [`wrapkit`](https://github.com/hmorao95/wrapkit),
required from PyPI as `wrapkit>=0.7,<0.8` in `pyproject.toml`: the package
logger and token redaction, CLI logging and the `main()` runner, the tidy shape,
polars conversion, file writing and the end-of-period rule. Fix shared bugs
there, release a new version, then raise the pin here.

## Setup

Managed with [uv](https://docs.astral.sh/uv/). One command:

```bash
uv sync
```

Run anything through `uv run` (the console script lives in `.venv`):

```bash
uv run pyentsoe areas
uv run python -m pyentsoe --help
```

Live use needs a personal token in the `ENTSOE_API_TOKEN` environment variable
(register on https://transparency.entsoe.eu/, then email
`transparency@entsoe.eu` asking for "Restful API access"). The test suite does
not need one.

## Quality gate (must pass before every commit)

CI runs exactly these; run them locally first:

```bash
uv run ruff check .
uv run ruff format --check .
uv run codespell src tests README.md CHANGELOG.md
uv run deptry src
uv run interrogate -c pyproject.toml src tests         # docstring coverage >= 95%
uv run mypy                                             # strict
uv run ty check
uv run pytest                                           # also checks pyproject == CITATION
uv sync --group docs && uv run sphinx-build -W --keep-going -b html docs docs/_build/html  # docs build
```

`uv run pytest` also enforces test coverage >= 97% (`fail_under` in
`[tool.coverage.report]`).
The docs build (warnings are errors) runs in `.github/workflows/docs.yml`; the
site is built and uploaded as an artifact, not deployed.

Do not weaken the gate to make it pass. Fix the code, or if a rule is genuinely
wrong for a case, add a narrowly-scoped ignore with a comment explaining why.

`uvx pre-commit run --all-files` runs the hooks in `.pre-commit-config.yaml`
(install them once with `uvx pre-commit install`). Besides ruff, codespell,
mypy and ty they validate `pyproject.toml` (validate-pyproject), check that
`uv.lock` matches it (uv-lock) and lint the workflows (zizmor, actionlint,
check-github-workflows). mypy and ty run through `uv run` at the locked
versions; every other hook is pinned to a commit SHA. Update them with
`uvx pre-commit autoupdate --freeze`, then set ruff and codespell back to the
versions in `uv.lock` if it moved them past those.

## Conventions

- **Docstrings**: verbose Google style: a summary line, an explanatory
  paragraph, then typed `Args:` / `Returns:` / `Raises:`. `interrogate` and the
  ruff `D`/`DOC` rules enforce this.
- **Typing**: `mypy --strict` and `ty` must pass; annotate everything.
  `from __future__ import annotations` is on.
- **Imports**: absolute (`from pyentsoe.parse import ...`); relative imports are
  banned. fire is imported lazily inside `main()` on purpose.
- **Exceptions**: assign the message to a `msg` variable, then `raise` (ruff
  `EM`). Library errors derive from `EntsoeError`.
- **HTTP**: every request goes through `EntsoeClient.raw` and `_fetch`
  (`requests`, via the client's `session`: one it creates with the package
  User-Agent, or a caller's `session=` used as passed), which handle the token,
  throttling, retries and the API's acknowledgement errors. The retry
  loop is the wrapper's own (it logs the WARNING lines); do not mount a urllib3
  `Retry` on the session. XML is parsed only through `pyentsoe.parse.parse_xml`.
- **Date ranges**: `start`/`end` are inclusive periods. A date or timestamp
  `end` is the exclusive upper instant; a year, quarter or month `end` covers
  that whole period (`_end_utc`), so `--start 2023 --end 2023` is all of 2023.
- **Secrets**: the token comes only from the `ENTSOE_API_TOKEN` environment
  variable or the `EntsoeClient` constructor. It travels as the
  `securityToken` query parameter, so it
  is never logged, written to a file or accepted as a CLI flag, every error message passes through `_redact`, and log records
  pass through `_REDACT_FILTER` (a `wrapkit.log.RedactFilter`: the
  `securityToken` pattern plus registered tokens), which sits on `pyentsoe`,
  `urllib3.connectionpool` and `urllib3.util.retry` (urllib3 logs full request
  URLs at DEBUG). Keep it that way, and test it.
- **Line length**: formatter targets 88; `E501` allows up to 150.

## No cache

- No disk cache of API answers (owner decision, 2026-12-05): provider terms
  restrict storing their content, so every call goes to the API. Do not add
  one back; exports the user asks for (`--out`, `to_parquet`, `update_csv`)
  are fine.

## Tests

- Never hit the network. An autouse `responses.RequestsMock` fixture (`api` in
  `tests/conftest.py`) intercepts every `requests` call, and an unregistered
  URL fails. Serve answers with the `fake_api` fixture or the helpers in
  `tests/fakes.py` (`serve`, `failing`); build XML with `document`,
  `time_series` and `period`.
  `time.sleep` is stubbed.
- CLI tests drive fire directly: `fire.Fire(cli._Cli, command=[...])`, or
  use the `cli_facade` fixture.
- Add tests for every new behavior; keep coverage healthy.

## Dependencies

- Add runtime deps with `uv add <pkg>`; dev/typing deps go in the `dev`/`typing`
  groups in `pyproject.toml`.
- A dependency used only indirectly (not imported) must be added to
  `[tool.deptry.per_rule_ignores] DEP002`.

## Writing for human readers

- Code comments, docstrings, docs, changelog entries, commit messages and PR
  descriptions are read later by someone who was not in the session that
  produced them. Write them for that reader.
- Describe the final code and facts you checked. Lead with the behaviour a
  user sees, or the problem being fixed, before the implementation, and spell
  functions, files and parameters exactly as the code does.
- Leave out abandoned approaches, intermediate edits, the tools and local
  commands used, branch or draft status and the session's history, unless the
  reader needs them.
- A PR description says what changed and why. It does not repeat the checks CI
  runs; it does mention what CI cannot show, such as a run against the live
  API or a decision about the source's data terms.
- Keep useful existing comments; change them only when the change makes them
  wrong.
- Before finishing, reread every text you changed as a reader with none of the
  session's context.

## Code review

- Review thoroughly: report bugs, regressions, missing or weak tests, unclear
  code, needless complexity and departures from this guide.
- Number the findings, order them from most to least severe, give the file and
  line of each and say whether it blocks the merge.
- Review the change itself: leave pre-existing problems in untouched code out
  of it, and do not hold human authors to rules meant only for agents (such as
  committing as the repo owner).

## Git and releases

- Work on a branch (`feature/…`, `fix/…`, `chore/…`), open a PR, and squash-merge
  once CI is green. Reference issues with `Closes #N`.
- **Commit as the repo owner.** Do not skip hooks or bypass signing.
- **Releasing** (SemVer): after merging to `main`,
  1. move the `[Unreleased]` changelog items under a new `## [X.Y.Z] - <date>`
     section and update the compare links at the bottom;
  2. bump the version in **`pyproject.toml`**, **`CITATION.cff`** (and its
     `date-released`), the README citation line, `pyentsoe.__version__` and
     **`uv.lock`** (`uv lock`);
  3. commit, push, wait for CI;
  4. `git tag -a vX.Y.Z` and `gh release create vX.Y.Z`.
- Releases are **GitHub releases only**: a published release does **not**
  publish to PyPI. The package is not on PyPI.
  `.github/workflows/publish.yml` (uv build + `uv publish` via PyPI Trusted
  Publishing, no token) runs only by hand (`workflow_dispatch`); run it on the
  release tag so it re-checks that the tag, `pyproject`, `CITATION` and `__version__`
  versions agree, after setting up the `pypi` environment and a trusted publisher.
