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

Backend CI runs for all pull requests targeting `develop` or `main`, and on
pushes to `develop`. Frontend CI runs for those pull requests and pushes only
when `frontend/**` or `.github/workflows/frontend.yml` changes. Both workflows
cancel superseded runs for the same pull request or branch.

The exact check names to use when configuring future branch protection rulesets
are:

- `Backend CI / checks` — backend install/import, pytest with informational
  coverage, and Ruff lint/format checks. The workflow retains `coverage.xml` as
  the `backend-coverage` artifact for 14 days.
- `Frontend CI / checks` — Svelte Check, ESLint, Prettier, Vitest, and Vite
  build.

After confirming successful runs, maintainers can require `Backend CI / checks`
on branches where that workflow is present. Do not require `Frontend CI / checks`
unconditionally while its workflow has path filters: backend-only or docs-only
PRs will not produce that check and may be blocked indefinitely. If required
frontend verification is desired, first make the check run or report a safe
successful skip for every PR. Coverage is informational; Codecov is not a
required check and no Codecov upload is configured.

### Security checks

CodeQL analyzes the Python backend and JavaScript/TypeScript frontend on pull
requests to `develop` and `main`, pushes to `develop`, and a weekly schedule.
This repository uses the advanced CodeQL workflow in
`.github/workflows/codeql.yml`. Check the repository's CodeQL settings before
enabling GitHub default setup; use only one setup to avoid duplicate analyses.
The CodeQL checks are:

- `CodeQL / Analyze (javascript-typescript)`
- `CodeQL / Analyze (python)`

Dependency Review uses the repository dependency graph and the Actions
variable `COMICFORGE_DEPENDENCY_REVIEW_ENABLED=true`. Both settings are
enabled for the upstream ComicForge repository. For a new repository or
fork, enable the dependency graph in Settings → Advanced Security, set the
variable in Settings → Secrets and variables → Actions → Variables, and
verify a test PR. When enabled, the job runs on PRs to `develop` and
`main` and fails on new moderate-or-higher vulnerabilities. If the variable
is unset, the job is explicitly skipped, not a verified scan. Never require
a skipped check; confirm an actual successful scan first. The check name is
`Dependency Review / review`.

Dependabot checks Python and npm manifests on `develop` and GitHub Actions
on the default branch weekly; the configuration becomes active when
`.github/dependabot.yml` is promoted to the default branch.

To enable secret scanning and push protection, open the repository's
**Settings → Code security and analysis** and enable each feature if it is
available for the repository's visibility and GitHub plan. Availability can
vary; these settings and their alerts cannot be configured by these workflows.
Do not add unavailable secret-scanning checks to rulesets. Add the security
checks above to rulesets only after successful runs confirm their exact names
and reliable availability on the target branches. Container vulnerability
scanning is deferred until issue #6 provides a buildable image; no Docker
manifest currently exists.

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
