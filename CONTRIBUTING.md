# Contributing

ComicForge is a single modular repository. The Python backend lives in
`backend/`; its importable code uses the `src/comicforge/` layout. ForgeCore is
the only package scaffolded so far. Add other modules only when their work is
approved and needed.

## Development setup

Use Python 3.13 or newer. From the repository root, create and activate a
virtual environment, then install the backend and its development tools:

```sh
python3.13 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install --editable "backend[dev]"
```

On Windows, create the environment with `py -3.13 -m venv .venv` and activate
it with `.venv\Scripts\activate`.

Start the development server from `backend/`:

```sh
python -m uvicorn comicforge.api.app:app --reload
```

The API is available at `http://127.0.0.1:8000`. Health and package version
information are exposed at `/api/health` and `/api/version`. Configure the
structured log level with `COMICFORGE_LOG_LEVEL` (`DEBUG`, `INFO`, `WARNING`,
`ERROR`, or `CRITICAL`); it defaults to `INFO`.

Run the backend tests and configured lint and format checks from `backend/`:

```sh
cd backend
python -m pytest
python -m ruff check .
python -m ruff format --check .
```

## Continuous integration

The GitHub Actions checks run for pull requests targeting `develop` or `main`.
The backend workflow also runs on pushes to `develop`; the frontend workflow
runs on pushes to `develop` when frontend files or its workflow change. Both
workflows cancel superseded runs for the same pull request or branch.

The exact check names to use when configuring future branch protection rulesets
are:

- `Backend CI / checks` — backend install/import, pytest with informational
  coverage, and Ruff lint/format checks. The workflow retains `coverage.xml` as
  the `backend-coverage` artifact for 14 days.
- `Frontend CI / checks` — Svelte Check, ESLint, Prettier, Vitest, and Vite
  build.

After confirming successful runs, repository maintainers can manually add these
checks to the `develop` and `main` rulesets as appropriate. Coverage is
informational; Codecov is not a required check and no Codecov upload is
configured.

## Project conventions

- Keep shared configuration, inventory, archive I/O, jobs, and flow execution
  in ForgeCore. Keep separately owned functionality in distinct modules when
  those modules are implemented; do not add placeholders for future work.
- Use `backend/pyproject.toml` for Python package metadata, supported Python
  version, and development dependencies. Runtime dependencies belong there only
  when introduced by an approved feature.
- Create local environments in `.venv/`. Keep local configuration in ignored
  `.env` files and commit only sanitized examples with placeholder values.
- Never commit credentials, populated environment files, private library paths,
  or real user data. Read secrets from the environment or an approved secret
  store; do not place them in source, tests, logs, or documentation.
- Before adding or publishing dependencies, review their licenses and security
  advisories for compatibility with the project's PolyForm Noncommercial
  license. The runtime dependencies are FastAPI, Uvicorn and Pydantic. Review both
  direct and transitive dependencies when updating them.

## Branching and pull requests

- `main` is the stable branch; routine development starts from `develop`.
- Create one focused feature, fix, or chore branch from `develop` for each
  issue. Open its pull request against `develop`.
- Use `main` for approved releases, hotfixes, and repository automation,
  as described in `AGENTS.md`. Do not push
  directly to protected branches.
- Keep each pull request scoped to one issue, describe its changes, and report
  the checks actually run. Reference the issue and use `Closes #N` only when
  the pull request fully addresses it.
