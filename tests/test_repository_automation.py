import importlib.util
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import call, patch


SCRIPT = Path(__file__).resolve().parents[1] / ".github" / "scripts" / "repository_automation.py"
SPEC = importlib.util.spec_from_file_location("repository_automation", SCRIPT)
automation = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(automation)


class LabelRulesTests(unittest.TestCase):
    def test_explicit_scope_beats_incidental_paths(self):
        self.assertEqual(automation.primary_area(
            ["backend/src/comicforge/core/archive.py", "Dockerfile", "docs/optimize.md"],
            "topic", "feat(optimize): compress", automation.load_rules(),
        ), "area: optimize")

    def test_specialized_module_beats_generic_backend_and_support_files(self):
        self.assertEqual(automation.primary_area(
            ["backend/src/comicforge/modules/tag/reconcile.py",
             "backend/tests/test_reconcile.py", "docs/setup.md", "README.md"],
            "topic", "fix: reconcile", automation.load_rules(),
        ), "area: tag")

    def test_ambiguous_cross_cutting_changes_abstain(self):
        self.assertIsNone(automation.primary_area(
            ["frontend/src/app.html", "backend/src/comicforge/core/config.py",
             "backend/src/comicforge/modules/audit/retention.py"],
            "topic", "fix(mvp): stabilize", automation.load_rules(),
        ))

    def test_unmatched_paths_do_not_infer_an_area(self):
        self.assertIsNone(automation.primary_area(
            ["random.txt"], "experiment", "refactor: experiment", automation.load_rules(),
        ))

    def test_dominant_area_and_corroborated_branch(self):
        self.assertEqual(automation.primary_area(
            ["backend/src/comicforge/core/config.py", "backend/src/comicforge/core/jobs.py",
             "frontend/src/app.html"],
            "topic", "fix: stabilize", automation.load_rules(),
        ), "area: core")
        self.assertEqual(automation.primary_area(
            ["backend/src/comicforge/modules/tag/reconcile.py", "frontend/src/app.html"],
            "fix/frontend/readiness", "fix: readiness", automation.load_rules(),
        ), "area: frontend")

    def test_existing_primary_area_is_not_expanded(self):
        item = {"title": "fix(mvp): stabilize", "head": {"ref": "topic"},
                "labels": [{"name": "area: core"}, {"name": "bug"}, {"name": "phase: mvp"}]}
        self.assertEqual(automation.primary_labels(
            item, ["frontend/src/app.html", "README.md"], automation.load_rules(),
        ), set())

    def test_issue_only_uses_first_allowlisted_form_field(self):
        self.assertEqual(automation.issue_area("### Module or area\n\nForgeTag\n\n### Details"), "area: tag")
        self.assertIsNone(automation.issue_area("Free text\n### Module or area\n\nForgeTag"))
        self.assertIsNone(automation.issue_area("### Module or area\n\npriority: p0"))

    @patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/repo"})
    @patch.object(automation, "api_pages")
    @patch.object(automation, "api_request")
    def test_labeler_posts_matching_labels_additively(self, api_request, api_pages):
        api_pages.side_effect = [
            [{"number": 7, "head": {"ref": "docs/update"}, "labels": []}],
            [{"filename": "README.md"}],
        ]
        automation.run_labeler()
        api_request.assert_called_once_with(
            "/repos/owner/repo/issues/7/labels", method="POST",
            payload={"labels": ["documentation"]},
        )

    def test_keyword_types_and_explicit_phases(self):
        for title, expected in [
            ("fix(mvp): stabilize", {"bug", "phase: mvp"}),
            ("feat(sync)!: export", {"enhancement"}),
            ("docs: setup", {"documentation"}),
            ("chore(ci): update", {"chore"}),
            ("fix(ci): repair", {"bug"}),
            ("[MVP] Bug: health status", {"bug", "phase: mvp"}),
            ("MVP: fix scheduler", {"bug", "phase: mvp"}),
            ("fix: avoid future bug", {"bug"}),
            ("please fix: example", set()),
            ("[mvp] [future] fix: conflict", {"bug"}),
        ]:
            self.assertEqual(automation.title_labels({"title": title}), expected)
        self.assertEqual(automation.title_labels({
            "title": "fix(mvp): update",
            "labels": [{"name": "enhancement"}, {"name": "phase: future"}],
        }), set())

    @patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/repo", "ISSUE_NUMBER": "7", "PR_NUMBER": ""})
    @patch.object(automation, "api_request")
    def test_issue_title_and_form_area(self, api_request):
        api_request.return_value = {
            "number": 7, "state": "open", "title": "[MVP] Bug: readiness", "labels": [],
            "body": "### Module or area\n\nFrontend",
        }
        automation.run_labeler()
        self.assertEqual(api_request.call_args_list[-1], call(
            "/repos/owner/repo/issues/7/labels", method="POST",
            payload={"labels": ["area: frontend", "bug", "phase: mvp"]},
        ))

    @patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/repo", "PR_NUMBER": "7", "ISSUE_NUMBER": ""})
    @patch.object(automation, "api_pages")
    @patch.object(automation, "api_request")
    def test_pr_event_only_fetches_target_and_adds_type_and_area(self, api_request, api_pages):
        api_request.return_value = {
            "number": 7, "state": "open", "head": {"ref": "topic"},
            "title": "fix(ui): repair", "labels": [],
        }
        api_pages.return_value = [{"filename": "frontend/src/app.html"}]
        automation.run_labeler()
        api_pages.assert_called_once_with("/repos/owner/repo/pulls/7/files")
        self.assertEqual(api_request.call_args_list, [
            call("/repos/owner/repo/pulls/7"),
            call("/repos/owner/repo/issues/7/labels", method="POST",
                 payload={"labels": ["area: frontend", "bug"]}),
        ])

    @patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/repo", "PR_NUMBER": "7", "ISSUE_NUMBER": ""})
    @patch.object(automation, "api_pages")
    @patch.object(automation, "api_request")
    def test_closed_pr_event_is_ignored(self, api_request, api_pages):
        api_request.return_value = {"state": "closed"}
        automation.run_labeler()
        api_request.assert_called_once_with("/repos/owner/repo/pulls/7")
        api_pages.assert_not_called()

    @patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/repo"})
    @patch.object(automation, "api_request")
    def test_existing_labels_not_reposted(self, api_request):
        automation.add_labels({"number": 7, "labels": [{"name": "area: tag"}]}, {"area: tag"})
        api_request.assert_not_called()


class MaintenanceRulesTests(unittest.TestCase):
    def test_report_escapes_user_controlled_markdown(self):
        self.assertEqual(automation.markdown_escape("[link](url)"), "\\[link\\]\\(url\\)")
        self.assertEqual(automation.markdown_code("topic`name"), "``topic`name``")

    def test_excludes_protected_and_reserved_or_open_pr_branches(self):
        self.assertTrue(automation.excluded_branch("topic", True, "trunk", set()))
        self.assertTrue(automation.excluded_branch("release/1.0", False, "trunk", set()))
        self.assertTrue(automation.excluded_branch("topic", False, "trunk", {"topic"}))
        self.assertFalse(automation.excluded_branch("topic", False, "trunk", set()))

    def test_staleness_uses_configurable_threshold(self):
        now = datetime(2026, 12, 19, tzinfo=timezone.utc)
        self.assertTrue(automation.is_older_than("2026-11-18T00:00:00Z", 30, now))
        self.assertFalse(automation.is_older_than("2026-12-01T00:00:00Z", 30, now))

    @patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/repo", "STALE_DAYS": "30"})
    @patch.object(automation, "api_pages")
    @patch.object(automation, "api_request")
    def test_maintenance_report_uses_fixtures_without_mutating_repository(self, api_request, api_pages):
        now = datetime.now(timezone.utc)
        old_date = (now - timedelta(days=40)).isoformat()
        recent_date = (now - timedelta(days=2)).isoformat()
        api_request.side_effect = lambda path, **kwargs: (
            {"default_branch": "main"}
            if path == "/repos/owner/repo"
            else {"commit": {"committer": {"date": old_date if path.endswith("sha-old") else recent_date}}}
        )
        api_pages.side_effect = [
            [
                {
                    "head": {"ref": "linked"},
                    "number": 11,
                    "title": "Old PR",
                    "html_url": "https://example.test/pull/11",
                    "updated_at": old_date,
                }
            ],
            [
                {"name": "main", "protected": False, "commit": {"sha": "sha-old"}},
                {"name": "linked", "protected": False, "commit": {"sha": "sha-old"}},
                {"name": "topic", "protected": False, "commit": {"sha": "sha-old"}},
                {"name": "recent", "protected": False, "commit": {"sha": "sha-recent"}},
            ],
            [
                {
                    "number": 12,
                    "title": "Needs area",
                    "html_url": "https://example.test/issues/12",
                    "labels": [{"name": "area:unknown"}],
                }
            ],
        ]

        with tempfile.NamedTemporaryFile(mode="r+", encoding="utf-8") as summary_file:
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": summary_file.name}):
                with patch("builtins.print"):
                    automation.run_maintenance()
            summary_file.seek(0)
            report = summary_file.read()

        self.assertIn("`topic`", report)
        self.assertNotIn("`linked`", report)
        self.assertNotIn("`main`", report)
        self.assertIn("Old PR", report)
        self.assertIn("Needs area", report)
        self.assertIn("area:unknown", report)
        self.assertTrue(all(call.kwargs.get("method", "GET") == "GET" for call in api_request.call_args_list))


if __name__ == "__main__":
    unittest.main()
