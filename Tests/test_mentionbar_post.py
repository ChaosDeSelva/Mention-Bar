import copy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Resources"))
import mentionbar_post as posting


ACTOR, VIEWER_ID, PR_ID = "me", "user-node", "pr-node"
HEAD, BASE, REQUEST = "1" * 40, "2" * 40, "a" * 64
URL = "https://github.com/owner/project/pull/7"
LINK = URL + "#pullrequestreview-12345"
BODY = "Consider handling the empty response.\n\n`result.first` can be absent."
ITEM = dict(id=REQUEST, viewer=ACTOR, repository="owner/project", number=7,
            head_sha=HEAD, base_sha=BASE, url=URL)


class FakeGitHub:
    def __init__(self):
        self.reviews = []
        self.state = "OPEN"
        self.draft = False
        self.head = HEAD
        self.viewer_id = VIEWER_ID
        self.permission = "READ"
        self.posts = []
        self.ambiguous = None
        self.pages = []
        self.queries = 0

    def api(self, endpoint, data):
        if endpoint == "graphql":
            self.queries += 1
            if self.pages:
                page = self.pages.pop(0)
            else:
                page = {"nodes": copy.deepcopy(self.reviews), "pageInfo": {"hasPreviousPage": False}}
            return {"data": {"viewer": {"id": self.viewer_id, "login": ACTOR}, "repository": {
                "nameWithOwner": "owner/project", "viewerPermission": self.permission, "isArchived": False,
                "pullRequest": {"id": PR_ID, "url": URL, "baseRefOid": BASE, "headRefOid": self.head,
                                "state": self.state, "isDraft": self.draft, "reviews": page}}}}
        if endpoint != "/repos/owner/project/pulls/7/reviews":
            raise AssertionError("Unexpected write endpoint " + endpoint)
        self.posts.append(copy.deepcopy(data))
        if self.ambiguous == "rejected":
            raise posting.GitHubRejection("Rejected")
        if self.ambiguous != "missing":
            self.reviews.append({"url": LINK, "state": "COMMENTED", "body": data["body"],
                                 "author": {"login": ACTOR}, "commit": {"oid": HEAD}})
        if self.ambiguous:
            raise posting.PostError("Lost response")
        return {"id": 12345, "state": "COMMENTED", "commit_id": data["commit_id"],
                "user": {"node_id": VIEWER_ID}, "body": data["body"], "html_url": LINK}


class PostingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.journal = Path(directory.name) / "posts.sqlite3"
        self.gh = FakeGitHub()

    def prepare(self, body=BODY, item=ITEM):
        return posting.prepare_post(item["id"], body, item, github=self.gh)

    def publish(self, post):
        return posting.publish_approved(post, github=self.gh, journal_path=self.journal)

    def test_confirmation_checks_do_not_write_and_submission_uses_exact_comment(self):
        post = self.prepare()
        self.assertEqual(self.gh.posts, [])
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.publish(post), {"status": "posted", "url": LINK})
        self.assertEqual(self.gh.posts, [{"commit_id": HEAD, "event": "COMMENT", "body": BODY}])
        self.assertEqual(self.publish(post), {"status": "already_posted", "url": LINK})
        self.assertEqual(len(self.gh.posts), 1)
        self.assertEqual(self.journal.stat().st_mode & 0o777, 0o600)

    def test_stale_head_changed_identity_closed_pr_and_lost_access_block_writes(self):
        for attr, value in (("head", "f" * 40), ("state", "MERGED"), ("viewer_id", "someone-else"),
                            ("permission", None)):
            with self.subTest(attr=attr):
                self.gh = FakeGitHub()
                post = self.prepare()
                setattr(self.gh, attr, value)
                with self.assertRaises(posting.PostError):
                    self.publish(post)
                self.assertEqual(self.gh.posts, [])

    def test_paused_at_final_write_boundary_cannot_post_or_leave_an_ambiguous_intent(self):
        frozen = self.prepare()
        def paused():
            self.assertEqual(self.gh.queries, 2)
            raise posting.PublicationPaused("Setting changed")
        with self.assertRaises(posting.PublicationPaused):
            posting.publish_approved(frozen, github=self.gh, journal_path=self.journal, write_guard=paused)
        self.assertEqual(self.gh.posts, [])
        self.assertEqual(self.publish(frozen)["status"], "posted")

    def test_invited_draft_may_be_reviewed_if_draft_state_matches(self):
        self.gh.draft = True
        post = self.prepare(item={**ITEM, "draft": True})
        self.assertTrue(post.draft)
        self.gh.draft = False
        with self.assertRaisesRegex(posting.PostError, "draft status"):
            self.publish(post)
        self.assertEqual(self.gh.posts, [])
        self.gh.draft = True
        self.assertEqual(self.publish(post)["status"], "posted")

    def test_rejects_mismatched_target_and_undisplayable_drafts_before_reading(self):
        for item, body in (({**ITEM, "number": 8}, BODY), ({**ITEM, "url": URL + "?u=evil"}, BODY),
                           ({**ITEM, "viewer": "baduser/.."}, BODY), (ITEM, ""), (ITEM, "a" * 8001),
                           (ITEM, "looks okay\rnope"), (ITEM, "unicode\u202eoverride")):
            with self.subTest(body=body[:15]):
                with self.assertRaises(posting.PostError):
                    self.prepare(body, item)
        self.assertEqual(self.gh.queries, 0)

    def test_pending_review_and_partial_history_block_writes(self):
        post = self.prepare()
        self.gh.pages = [{"nodes": [], "pageInfo": {"hasPreviousPage": True, "startCursor": "prev"}},
                         {"nodes": [{"state": "PENDING", "author": {"login": ACTOR}}],
                          "pageInfo": {"hasPreviousPage": False}}]
        with self.assertRaisesRegex(posting.PostError, "pending GitHub review"):
            self.publish(post)
        self.gh.pages = [{"nodes": [], "pageInfo": {"hasPreviousPage": True}}]
        with self.assertRaises(posting.PostError):
            self.publish(post)
        self.assertEqual(self.gh.posts, [])

    def test_confirmed_duplicate_remote_review_is_never_submitted_again(self):
        post = self.prepare()
        self.gh.reviews = [{"url": LINK, "state": "COMMENTED", "author": {"login": ACTOR},
                            "commit": {"oid": HEAD}, "body": BODY}]
        self.assertEqual(self.publish(post), {"status": "already_posted", "url": LINK})
        self.assertEqual(self.gh.posts, [])

    def test_ambiguous_success_is_reconciled_and_unknown_outcome_is_not_retried(self):
        self.gh.ambiguous = "missing"
        post = self.prepare()
        with self.assertRaisesRegex(posting.PostError, "could not be confirmed"):
            self.publish(post)
        with self.assertRaisesRegex(posting.PostError, "earlier submission"):
            self.publish(post)
        with self.assertRaisesRegex(posting.PostError, "different review"):
            self.publish(self.prepare("Different feedback"))
        self.assertEqual(len(self.gh.posts), 1)
        self.journal = self.journal.with_name("other.sqlite3")
        self.gh.ambiguous = "accepted"
        self.assertEqual(self.publish(post)["url"], LINK)
        self.assertEqual(self.publish(post)["status"], "already_posted")
        self.assertEqual(len(self.gh.posts), 2)

    def test_gh_credentials_are_pinned_and_review_data_goes_on_stdin(self):
        with patch.object(posting, "gh_executable", return_value="/example/gh"), \
                patch.object(posting.subprocess, "run", side_effect=[
                    subprocess.CompletedProcess([], 0, "example-credential\n"),
                    subprocess.CompletedProcess([], 0, "HTTP/2.0 200 OK\r\nContent-Type: application/json\r\n\r\n{}"),
                ]) as run:
            github = posting.GitHub(pin_token=True)
            github.api("/example", {"body": BODY})
        args, kwargs = run.call_args
        self.assertNotIn("example-credential", str(args[0]))
        self.assertEqual(kwargs["env"]["GH_TOKEN"], "example-credential")
        self.assertNotIn(BODY, str(args[0]))
        self.assertEqual(args[0][-2:], ["--input", "-"])
        self.assertEqual(posting.json.loads(kwargs["input"]), {"body": BODY})

    def test_definite_http_rejection_allows_a_freshly_confirmed_retry(self):
        self.gh.ambiguous = "rejected"
        with self.assertRaises(posting.GitHubRejection):
            self.publish(self.prepare())
        self.assertEqual(self.gh.reviews, [])
        self.gh.ambiguous = None
        self.assertEqual(self.publish(self.prepare())["status"], "posted")

        for code, expected in ((403, posting.GitHubRejection), (422, posting.GitHubRejection), (502, posting.PostError)):
            err = subprocess.CalledProcessError(1, "/example/gh", output=f"HTTP/2.0 {code} Error\n\n{{}}")
            with patch.object(posting.subprocess, "run", side_effect=err), self.assertRaises(expected) as caught:
                posting._run("/example/gh", ["api", "--include"], {})
            self.assertIs(type(caught.exception), expected)


if __name__ == "__main__":
    unittest.main()
