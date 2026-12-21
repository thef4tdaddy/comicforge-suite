# Repository intake and maintenance

## Labels and area automation

Reuse the repository's existing labels: `area: core`, `area: backend`, `area: frontend`, `area: tag`, `area: optimize`, `area: audit`, `area: lists`, `area: sync`, `area: mcp`, `area: ci`, `area: deployment`, `area: security`, and `documentation`.

The shared allowlist in `.github/label-rules.json` maps paths, title scopes and branch prefixes to labels. PR opening, reopening, updates, title edits and ready-for-review events targeting `main` or `develop` label the individual PR. Scheduled runs reconcile open PRs every 30 minutes as a fallback; manual runs on the default branch remain available. The label-only workflow checks out trusted default-branch code, never PR head or merge code.

Use labels as project filters, not as a list of every file a PR touches:

- **Type:** `fix` / `bug` → `bug`; `feat` / `feature` → `enhancement`; `chore`, `ci`, `build`, `test`, `refactor` → `chore`; `docs` → `documentation`. Recognize explicit title prefixes and bracket markers, including scoped/Conventional Commits titles.
- **Phase:** explicit `[MVP]`, `MVP:`, or `fix(mvp):` → `phase: mvp` (likewise foundation/future). Do not infer phase from incidental words in descriptions or title prose. Conflicting signals are left for manual review.
- **Area:** at most one automatic primary area. Recognized title scopes win; a matching branch prefix or dominant implementation path is the fallback. Ignore incidental docs/tests when implementation files are present, prefer specific modules over generic backend, and leave ambiguous PRs unclassified. Documentation-only work uses `documentation` without adding a redundant area.
- **Issues:** use the same type/phase keywords and the explicit issue-form area (or recognized title scope). Never add more areas when one is already selected.

Existing classifications are never removed or overridden, including manually selected multiple areas. Priorities and agent readiness remain manual. For example, a cross-cutting `fix(mvp): stabilize` receives `bug` and `phase: mvp`, and at most one primary area, rather than a label for every affected component.

## Repository maintenance workflow

`.github/workflows/repository-maintenance.yml` runs weekly on Mondays at 09:17 UTC and can also be started with **Actions → Repository maintenance report → Run workflow**. The manual `stale_days` input defaults to 30. The job reports, in its summary:

- old topic branches that are not protected and are not associated with an open same-repository PR;
- open pull requests not updated within the threshold;
- open issues and pull requests missing an allowlisted area or documentation label; and
- unrecognized `area:` labels.

The report is read-only. Old or abandoned branches are never deleted or treated as safe to delete. Protected branches, the default branch, `main`, `develop`, `release`, `release/*`, `release-*`, `release_*`, `releases/*`, and branches used by open PRs are excluded from stale-branch reporting. No issue or pull request is automatically closed or deleted.

For merged pull requests, prefer GitHub's built-in **Automatically delete head branches** repository setting. This uses GitHub's merge state (including squash merges) rather than guessing from commit ancestry. Do not infer that a branch was merged from matching commits: squash merges create new commits, so ancestry checks cannot prove the source branch is safe to remove. No optional branch cleanup mode is provided.

## GitHub Projects setup

Use the existing **ComicForge Development** GitHub Project rather than creating a duplicate. Suggested status options are Backlog, Ready, In Progress, In Review, Blocked and Done. Use views filtered by `phase: foundation`, `phase: mvp`, `phase: future`, `bug`, `chore`, `enhancement`, and `agent-ready` respectively.

Configure native project auto-add for issues in this repository and use native status automation for closed issues and merged PRs. Add existing issues manually in bulk because auto-add is not retroactive. No project token or automatic issue closure is needed.

## Permissions, verification, and rollback

The area-label workflow requires only `contents: read`, `pull-requests: read`, and `issues: write`. The scheduled/manual report uses `contents: read`, `issues: read`, and `pull-requests: read`. Both workflows pin `actions/checkout` to a full commit SHA, disable persisted checkout credentials, and use no third-party action or external secret.

To verify label behavior without a live PR, run the focused tests with `python3 -m unittest discover -s tests`. The maintenance workflow is safe to run manually: it only reads repository data and writes a job summary.

To roll back, disable either workflow in **Actions** or revert its workflow file. Remove `.github/label-rules.json` or revert its relevant entries to stop future automatic area labels. Existing labels are intentionally left in place and can be removed manually if desired. Disable automatic head-branch deletion separately in repository settings if that built-in behavior should stop.
