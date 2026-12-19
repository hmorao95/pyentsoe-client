# Installation

Requires Python 3.12 or newer.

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

## Optional extras

`polars` adds polars output (`as_polars=True`):

```bash
pip install "pyentsoe-client[polars]"      # or: uv add "pyentsoe-client[polars]"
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
never written to disk. The command line reads the
token only from `ENTSOE_API_TOKEN`, so it never ends up in your shell history.

The test suite does not need a token.
