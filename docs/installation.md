# Installation

Requires Python 3.10 or newer.

The package is not on PyPI yet, so install it from GitHub. To work on a clone
you need [git](https://git-scm.com/downloads) and
[uv](https://docs.astral.sh/uv/):

```bash
git clone https://github.com/hmorao95/entsoe-api.git
cd entsoe-api
uv sync
```

Or add it to another uv project:

```bash
uv add git+https://github.com/hmorao95/entsoe-api.git
```

## Optional extras

`polars` adds polars output (`as_polars=True`):

```bash
uv add "entsoe-api[polars] @ git+https://github.com/hmorao95/entsoe-api.git"
```

## API token

You need a free personal token. Register on the Transparency Platform, then
email `transparency@entsoe.eu` with the subject "Restful API access". The client
reads the token from the `ENTSOE_API_TOKEN` environment variable or a
constructor argument (`EntsoeClient(token=...)`).

PowerShell:

```powershell
$env:ENTSOE_API_TOKEN = "your-token"
```

macOS or Linux:

```bash
export ENTSOE_API_TOKEN="your-token"
```

Do not commit it: `.gitignore` excludes `.env` files. The API carries the token
as a query parameter, so the client removes it from every error message. It is
never written to disk or used in a cache filename. The command line reads the
token only from `ENTSOE_API_TOKEN`, so it never ends up in your shell history.

The test suite does not need a token.
