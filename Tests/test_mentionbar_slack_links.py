import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Resources"))
import mentionbar_slack_links as links

PR = "https://github.com/org/repo/pull/12"
ISSUE = "https://github.com/org/repo/issues/3"
LINEAR_ISSUE = "https://linear.app/team/issue/DEV-5"
LINEAR_DOC = "https://linear.app/team/project/example/document/spec-a1b2c3d4e5f6"
LINEAR_REVIEW = "https://linear.app/team/review/wip-a1b2c3d4e5f6"


class SlackLinkTests(unittest.TestCase):
    def test_only_known_objects_reach_a_read_service(self):
        urls = [
            "https://github.com.evil.test/org/repo/pull/12",
            "https://github.com@evil.test/org/repo/pull/12",
            "https://linear.app:9999/team/issue/DEV-5",
            "https://github.com/org/repo/compare/arbitrary",
            "https://linear.app/team/issue/../../file",
            "https://linear.app/team/settings",
            "https://github.com/o/r/pull/12%0a",
            "file:///private/data",
        ]
        gh, lin = Mock(), Mock()
        self.assertEqual(links.resolve(urls, read=gh, session=lin), {})
        gh.assert_not_called()
        lin.assert_not_called()

    def test_one_github_query_preserves_partial_results_and_checks_target_identity(self):
        gh = Mock(
            return_value={
                "data": {
                    "r0": {"node": {"title": "Title\n one", "url": PR, "state": "OPEN", "isDraft": True}},
                    "r1": {"node": {"title": "Wrong", "url": ISSUE + "5", "state": "OPEN"}},
                }
            }
        )
        result = links.resolve([PR, PR, ISSUE], read=gh)
        self.assertEqual(result[PR], {"title": "Title one", "status": "Draft", "unavailable": False})
        self.assertEqual(result[ISSUE], links.UNKNOWN)
        gh.assert_called_once()
        query = gh.call_args.args[0][-1]
        self.assertIn("pullRequest(number:12)", query)
        self.assertIn("issue(number:3)", query)
        self.assertNotIn("mutation", query.lower())
        self.assertNotIn("body", query)

    def test_one_linear_connection_for_issue_document_and_review(self):
        client = Mock()
        client.call.side_effect = [
            {"url": LINEAR_ISSUE + "/renamed", "title": "The issue", "status": "Done"},
            {"url": "https://linear.app/team/document/edited-name-a1b2c3d4e5f6", "title": "A document"},
            {"appUrl": LINEAR_REVIEW, "url": PR, "title": "A review", "status": "approved"},
        ]

        @contextmanager
        def session(token):
            self.assertEqual(token, "fixture")
            yield client

        urls = [LINEAR_ISSUE, LINEAR_DOC, LINEAR_REVIEW]
        results = links.resolve(urls, token="fixture", session=session)
        self.assertEqual([results[u]["title"] for u in urls], ["The issue", "A document", "A review"])
        self.assertEqual(results[LINEAR_REVIEW]["status"], "Approved")
        self.assertEqual(
            [c.args[0] for c in client.call.call_args_list], ["get_issue", "get_document", "get_diff"]
        )
        self.assertEqual(client.call.call_args_list[1].args[1], {"id": "a1b2c3d4e5f6"})

    def test_failed_and_cross_workspace_links_remain_available_without_misattribution(self):
        client = Mock()
        client.call.side_effect = [
            links.FeedError(),
            {"url": LINEAR_DOC.replace("/team/", "/else/"), "title": "Else"},
        ]

        @contextmanager
        def session(token):
            yield client

        self.assertEqual(
            links.resolve([LINEAR_ISSUE, LINEAR_DOC], session=session),
            {LINEAR_ISSUE: links.UNKNOWN, LINEAR_DOC: links.UNKNOWN},
        )
        self.assertEqual(links.resolve([PR], read=Mock(side_effect=links.ReviewError())), {PR: links.UNKNOWN})

    def test_batch_bounds(self):
        read = Mock(return_value={"data": {}})
        targets = [f"https://github.com/org/repo/pull/{n}" for n in range(1, 100)]
        results = links.resolve(targets, read=read)
        self.assertEqual(len(results), links.MAX_LINKS)
        self.assertEqual(list(results), targets[: links.MAX_LINKS])
        read.assert_called_once()
