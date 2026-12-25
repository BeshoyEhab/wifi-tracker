# Contributing to WiFi Tracker

Thanks for your interest in contributing!

## Getting Started

1. Fork the repository
2. Clone your fork:
   ```bash
   git clone https://github.com/your-username/wifi-tracker.git
   cd wifi-tracker
   ```
3. Create a branch:
   ```bash
   git checkout -b my-feature
   ```

## Development Setup

With [uv](https://docs.astral.sh/uv/), there is nothing to set up: the commands
below fetch the tools they need. Otherwise:

```bash
pip install -e . pytest pytest-cov ruff mypy pre-commit
```

and run the same tools without the `uvx` / `uv run --with ...` prefix.

## Pre-commit Hooks

This project uses pre-commit hooks to ensure code quality. Set them up after cloning:

```bash
pre-commit install
```

Hooks will run automatically on `git commit`. To run them manually:

```bash
pre-commit run --all-files
```

## CI-equivalent Checks (Local)

Run these before pushing to avoid CI failures:

```bash
# Linting
uvx ruff check .
uvx ruff format --check .

# Type checking (optional but recommended)
uv run --with mypy mypy wifi_tracker_modules/

# Tests
uv run --with pytest pytest
```

## Making Changes

- Follow existing code style (no comments unless asked)
- Run the linter before committing:
  ```bash
  uvx ruff check .
  ```
- Run tests:
  ```bash
  uv run --with pytest pytest
  ```
- Make sure both pass before submitting a PR

## Things to Know

- **Tests must not touch real data.** Use the `data_manager` fixture, or point the
  `XDG_*` variables at a temporary directory. Never kill real processes.
- **The daemon and the CLI are separate processes** sharing one database. Edit
  limits through `DataManager._edit_limits()`, which re-reads them inside the write
  transaction; writing back an in-memory copy undoes the other process's changes.
- **SQLite stays on the monitoring loop's thread.** Background threads hand their
  results back through a queue.
- **Don't block the monitoring loop.** Traffic during a stall over 5 seconds is lost.
- **`perapp_collector.py` runs as root with the system Python**, so it may only use
  the standard library. Users must reinstall it after a change; say so in the changelog.
- **New commands** need an entry in `_ALL_COMMANDS`, `_COMMAND_FLAGS` and a
  `_completer` where useful, plus the help text, README table and changelog.

The README's Architecture section describes each module. Design notes for larger
changes are in `docs/superpowers/`.

## Pull Requests

- Keep PRs focused on one change
- Write a clear description of what changed and why
- Reference any related issues

## Releasing

1. Set the version in `pyproject.toml` and `wifi_tracker_modules/__init__.py`, run
   `uv lock`, and date the changelog entry.
2. Commit, push, and wait for CI to pass.
3. Tag it: `git tag -a v1.2.3 -m "v1.2.3"` and `git push origin v1.2.3`.
4. Publish a GitHub release for the tag. `.github/workflows/publish.yml` then tests,
   builds and uploads to PyPI. A version can never be uploaded twice.

One-time PyPI setup (trusted publisher): project `wifi-usage-tracker`, owner `BeshoyEhab`,
repository `wifi-tracker`, workflow `publish.yml`, environment `pypi`.

## Reporting Issues

Open an issue on GitHub with:
- What you expected to happen
- What actually happened
- Steps to reproduce
- Your OS and Python version

## License

By contributing, you agree that your contributions will be licensed under the MIT License.
