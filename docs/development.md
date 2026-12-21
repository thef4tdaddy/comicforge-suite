# Development workflow

The root [AGENTS.md](../AGENTS.md) is authoritative. Select a Forge specialist in GitHub Copilot when assigning work; profiles live in .github/agents and become discoverable from the default branch. No model is pinned. Reviewer and Planner are read-only profiles.

Application work branches from and targets develop. Repository-only templates and agent profiles branch from and target main; after approved merge, synchronize main into develop. Keep one assigned PR for related corrections. Do not promote application changes as part of repository maintenance.

Implementation agents add regression tests and report actual checks. GitHub Actions gates automated validation on the final head. Supervising review focuses on source, safety and acceptance criteria rather than duplicating CI. Owner approval is required before merge, issue closure, stable release or deployment. Preview publication follows approved develop workflows; stable promotion and version tags are separate owner decisions. Live NAS acceptance is separate from CI.
