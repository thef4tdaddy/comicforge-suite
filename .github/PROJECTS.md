# Repository intake and maintenance

## Labels and area automation

Create these repository labels before merging or enabling the workflows. Existing `bug` and `enhancement` labels continue to be applied by the issue forms.

| Label | Area |
| --- | --- |
| `area:forgecore` | ForgeCore |
| `area:forgetag` | ForgeTag |
| `area:forgeoptimize` | ForgeOptimize |
| `area:forgeaudit` | ForgeAudit |
| `area:forgelists` | ForgeLists |
| `area:forgesync` | ForgeSync |
| `area:docs` | Documentation |
| `area:tooling` | Repository tooling |
| `area:general` | Cross-cutting or other |

`.github/label-rules.json` is the allowlist shared by the labeler and maintenance report. The labeler runs on `pull_request_target` events of type `opened`, `reopened`, `synchronize`, and `edited`; it adds matching area labels based on changed paths and recognized branch prefixes. It never removes or replaces labels. Add or update rules there when modules or branch naming conventions change. Paths not covered by a rule receive no inferred area label.

Issue forms retain the `bug` or `enhancement` label and ask reporters to select a module or area. That selection is intake information only and is not automatically translated into labels. Free-form issue text is never parsed for labels, priority, phase, or agent readiness; apply those judgments manually.

The label workflow uses `pull_request_target` to allow label writes, but checks out and executes only the repository's default branch. It does not check out or run code from the pull request's base or head branch. Its permissions are limited to reading contents and pull requests and writing issue labels.

## Repository maintenance workflow

`.github/workflows/repository-maintenance.yml` runs weekly on Mondays at 09:17 UTC and can also be started with **Actions → Repository maintenance report → Run workflow**. The manual `stale_days` input defaults to 30. The job reports, in its summary:

- old topic branches that are not protected and are not associated with an open same-repository PR;
- open pull requests not updated within the threshold;
- open issues and pull requests missing an allowlisted area label; and
- unrecognized `area:` labels.

The report is read-only. Old or abandoned branches are never deleted or treated as safe to delete. Protected branches, the default branch, `main`, `develop`, `release`, `release/*`, `release-*`, `release_*`, `releases/*`, and branches used by open PRs are excluded from stale-branch reporting. No issue or pull request is automatically closed or deleted.

For merged pull requests, prefer GitHub's built-in **Automatically delete head branches** repository setting. This uses GitHub's merge state (including squash merges) rather than guessing from commit ancestry. Do not infer that a branch was merged from matching commits: squash merges create new commits, so ancestry checks cannot prove the source branch is safe to remove. No optional branch cleanup mode is provided.

## GitHub Projects setup

Create one GitHub Project named **ComicForge** and configure its Status options as **Todo**, **In Progress**, **Future**, and **Done**. Configure these views:

1. **Backlog** — items with Status **Todo**.
2. **Active development** — items with Status **In Progress**.
3. **Bugs** — filter to the `bug` label.
4. **Future work** — items with Status **Future**.

Use the Project's native status field and built-in workflows: set new project items to **Todo**, and keep the built-in rules that set closed issues and merged pull requests to **Done**. Do not enable auto-close workflows; no issue should be closed by project automation. Set **Future** manually when appropriate rather than inferring it from text or labels. Configure native auto-add to include all issues from this repository (not pull requests); no project token, PAT, or API automation is needed. Native auto-add is not retroactive: use **Add item** in the Project to add existing issues (or select a batch from the repository) when first setting it up.

## Permissions, verification, and rollback

The area-label workflow requires only `contents: read`, `pull-requests: read`, and `issues: write`. The scheduled/manual report uses `contents: read`, `issues: read`, and `pull-requests: read`. Both workflows pin `actions/checkout` to a full commit SHA, disable persisted checkout credentials, and use no third-party action or external secret.

To verify label behavior without a live PR, run the focused tests with `python3 -m unittest discover -s tests`. The maintenance workflow is safe to run manually: it only reads repository data and writes a job summary.

To roll back, disable either workflow in **Actions** or revert its workflow file. Remove `.github/label-rules.json` or revert its relevant entries to stop future automatic area labels. Existing labels are intentionally left in place and can be removed manually if desired. Disable automatic head-branch deletion separately in repository settings if that built-in behavior should stop.
