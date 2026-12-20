#!/usr/bin/env python3
import fnmatch
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[2]
RULES_PATH = ROOT / ".github" / "label-rules.json"
AREA_LABELS = set(json.loads(RULES_PATH.read_text())["areas"])
PR_TYPE_LABELS = {"fix": "bug", "feat": "enhancement", "docs": "documentation"}
ALLOWED_LABELS = AREA_LABELS | set(PR_TYPE_LABELS.values())


def load_rules():
    return json.loads(RULES_PATH.read_text())["areas"]


def labels_for_changes(paths, branch, rules):
    labels = set()
    for label, rule in rules.items():
        if any(fnmatch.fnmatchcase(path, pattern) for path in paths for pattern in rule["paths"]):
            labels.add(label)
        if any(branch.startswith(prefix) for prefix in rule["branches"]):
            labels.add(label)
    return labels


def pr_type_labels(pull):
    # Preserve explicit human classification; do not infer type from free text.
    existing = {label["name"] for label in pull.get("labels", [])}
    match = re.match(r"^(fix|feat|docs)(?:\([^()\r\n]+\))?!?:\s+", pull.get("title") or "")
    if not match:
        return set()
    label = PR_TYPE_LABELS[match.group(1)]
    if label in {"bug", "enhancement"} and existing & {"bug", "enhancement"}:
        return set()
    return {label}


def excluded_branch(name, is_protected, default_branch, open_pr_heads):
    return (
        is_protected
        or name in {default_branch, "main", "develop"}
        or name == "release"
        or name.startswith(("release/", "release-", "release_", "releases/"))
        or name in open_pr_heads
    )


def is_older_than(value, days, now):
    timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return now - timestamp > timedelta(days=days)


def api_request(path, method="GET", payload=None):
    api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    token = os.environ["GITHUB_TOKEN"]
    body = json.dumps(payload).encode() if payload is not None else None
    request = Request(
        f"{api_url}{path}",
        data=body,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer " + token,
            "X-GitHub-Api-Version": "2022-11-28",
            **({"Content-Type": "application/json"} if body is not None else {}),
        },
    )
    try:
        with urlopen(request, timeout=30) as response:
            return json.loads(response.read()) if response.length != 0 else None
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"GitHub API {method} {path} failed ({error.code}): {detail}") from error


def api_pages(path, params=None):
    page = 1
    results = []
    while True:
        query = urlencode({**(params or {}), "per_page": 100, "page": page})
        items = api_request(f"{path}?{query}")
        results.extend(items)
        if len(items) < 100:
            return results
        page += 1


def repo_path():
    return f"/repos/{os.environ['GITHUB_REPOSITORY']}"


ISSUE_AREA_LABELS = {
    "ForgeCore": "area: core",
    "ForgeTag": "area: tag",
    "ForgeOptimize": "area: optimize",
    "ForgeAudit": "area: audit",
    "ForgeLists": "area: lists",
    "ForgeSync": "area: sync",
    "Documentation": "documentation",
    "Repository tooling": "area: ci",
    "Backend": "area: backend",
    "Frontend": "area: frontend",
    "Deployment": "area: deployment",
    "Security": "area: security",
    "MCP": "area: mcp",
}


def issue_area(body):
    # Only the first form field is recognized; never infer priority or readiness.
    lines = (body or "").strip().splitlines()
    if not lines or lines[0].strip() != "### Module or area":
        return None
    value = next((line.strip() for line in lines[1:] if line.strip()), "")
    return ISSUE_AREA_LABELS.get(value)


def add_labels(item, labels):
    existing = {label["name"] for label in item.get("labels", [])}
    missing = sorted((set(labels) & ALLOWED_LABELS) - existing)
    if missing:
        api_request(f"{repo_path()}/issues/{item['number']}/labels",
                    method="POST", payload={"labels": missing})
        print(f"Item #{item['number']}: added {', '.join(missing)}")


def run_labeler():
    # All runs use trusted base/default branch code. PR content is data only.
    if os.environ.get("ISSUE_NUMBER"):
        item = api_request(f"{repo_path()}/issues/{int(os.environ['ISSUE_NUMBER'])}")
        if item["state"] == "open" and "pull_request" not in item:
            label = issue_area(item.get("body"))
            if label:
                add_labels(item, {label})
        return
    if os.environ.get("PR_NUMBER"):
        pull = api_request(f"{repo_path()}/pulls/{int(os.environ['PR_NUMBER'])}")
        pulls = [pull] if pull["state"] == "open" else []
    else:
        pulls = api_pages(f"{repo_path()}/pulls", {"state": "open"})
    rules = load_rules()
    for pull in pulls:
        changed_files = api_pages(f"{repo_path()}/pulls/{pull['number']}/files")
        paths = [file["filename"] for file in changed_files]
        add_labels(pull, labels_for_changes(paths, pull["head"]["ref"], rules) | pr_type_labels(pull))


def markdown_list(items, empty_message):
    if not items:
        return f"- {empty_message}\n"
    return "".join(f"- {item}\n" for item in items)


def markdown_escape(value):
    special = set("\\`*_{}[]()#+-.!|<>")
    return "".join(f"\\{character}" if character in special else character for character in str(value))


def markdown_code(value):
    value = str(value)
    longest = max((len(run) for run in re.findall(r"`+", value)), default=0)
    delimiter = "`" * (longest + 1)
    padding = " " if value.startswith(("`", " ")) or value.endswith(("`", " ")) else ""
    return f"{delimiter}{padding}{value}{padding}{delimiter}"


def run_maintenance():
    days = int(os.environ.get("STALE_DAYS", "30"))
    if days < 1:
        raise ValueError("STALE_DAYS must be a positive integer")
    now = datetime.now(timezone.utc)
    repository = api_request(repo_path())
    default_branch = repository["default_branch"]
    pulls = api_pages(f"{repo_path()}/pulls", {"state": "open"})
    open_pr_heads = {pull["head"]["ref"] for pull in pulls}
    branches = api_pages(f"{repo_path()}/branches")

    stale_branches = []
    for branch in branches:
        name = branch["name"]
        if excluded_branch(name, branch.get("protected", False), default_branch, open_pr_heads):
            continue
        commit = api_request(f"{repo_path()}/commits/{branch['commit']['sha']}")
        committed_at = commit["commit"]["committer"]["date"]
        if is_older_than(committed_at, days, now):
            age = (now - datetime.fromisoformat(committed_at.replace("Z", "+00:00"))).days
            stale_branches.append(f"{markdown_code(name)} — last commit {age} days ago (review only; no deletion)")

    stale_pulls = []
    for pull in pulls:
        if is_older_than(pull["updated_at"], days, now):
            age = (now - datetime.fromisoformat(pull["updated_at"].replace("Z", "+00:00"))).days
            title = markdown_escape(pull["title"])
            stale_pulls.append(f"#{pull['number']} [{title}]({pull['html_url']}) — not updated for {age} days")

    missing_areas = []
    unknown_areas = []
    for item in api_pages(f"{repo_path()}/issues", {"state": "open"}):
        labels = {label["name"] for label in item.get("labels", [])}
        area_labels = labels & AREA_LABELS
        is_pr = "pull_request" in item
        kind = "PR" if is_pr else "issue"
        number = item["number"]
        if not area_labels:
            title = markdown_escape(item["title"])
            missing_areas.append(f"{kind} #{number} [{title}]({item['html_url']})")
        for label in sorted(label for label in labels if label.startswith("area:") and label not in AREA_LABELS):
            unknown_areas.append(f"{kind} #{number} has unrecognized label {markdown_code(label)}")

    summary = (
        f"## Repository maintenance report\n\n"
        f"Read-only report; no branches, issues, or pull requests are changed. "
        f"Stale threshold: **{days} days**.\n\n"
        f"### Stale topic branches\n"
        f"{markdown_list(stale_branches, 'No stale topic branches found.')}\n"
        f"### Open pull requests not updated recently\n"
        f"{markdown_list(stale_pulls, 'No old open pull requests found.')}\n"
        f"### Open issues and pull requests missing an area label\n"
        f"{markdown_list(missing_areas, 'All open items have an area label.')}\n"
        f"### Unrecognized area labels\n"
        f"{markdown_list(unknown_areas, 'No unrecognized area labels found.')}"
    )
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary_file:
            summary_file.write(summary)
    print(summary)


def main():
    mode = os.environ.get("ACTION_MODE")
    if mode == "label":
        run_labeler()
    elif mode == "maintenance":
        run_maintenance()
    else:
        raise ValueError("ACTION_MODE must be 'label' or 'maintenance'")


if __name__ == "__main__":
    try:
        main()
    except (HTTPError, KeyError, ValueError, RuntimeError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)
