# CLAUDE.md

This project's agent instructions live in [AGENTS.md](AGENTS.md). Read and follow
them.

@AGENTS.md

Key reminders for this repo:

- Run the full quality gate before committing (see AGENTS.md): ruff,
  ruff-format, codespell, deptry, interrogate, mypy, ty, pytest (which also
  checks that the versions agree).
- Branch, open a PR, squash-merge when CI is green.
- Commit as the repository owner; never add a Co-Authored-By or AI-authorship
  trailer to commits, tags or PRs.
- The ENTSO-E token is a secret: never log it, write it to a file, put it in a
  cache filename or accept it as a CLI flag. It comes only from
  `ENTSOE_API_TOKEN` (or the `EntsoeClient` constructor).
- Releases bump the version in `pyproject.toml`, `CITATION.cff`, the README
  citation, `pyentsoe.__version__` and `uv.lock` together.
