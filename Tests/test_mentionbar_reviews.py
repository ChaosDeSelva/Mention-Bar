import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from contextlib import closing

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Resources"))
from mentionbar_reviews import ReviewQueue, ReviewError, candidates, verified_reviews


HEAD, BASE = "1" * 40, "2" * 40
TARGET = ("org", "repo", 12)


def alert(reason="review_requested", when=100, source="github", url="https://github.com/Org/Repo/pull/12"):
    return {"source": source, "id": f"github:123:{reason}:{when}", "url": url, "title": "private title"}


def pr(requester="me", request_id="R1", head=HEAD, **changes):
    source = {"id": "PR_ID", "state": "OPEN", "isDraft": False, "author": {"login": "owner"},
              "headRefOid": head, "baseRefOid": BASE, "body": "", "createdAt": "2020-01-01T00:00:00Z",
              "lastEditedAt": None, "reviewRequests": {"nodes": [], "pageInfo": {"hasNextPage": False}}}
    if requester:
        source["reviewRequests"]["nodes"].append({"id": request_id, "requestedReviewer": {"login": requester}})
    return {**source, **changes}


class GitHubFixture:
    def __init__(self, pull, extra_pages=None):
        self.pull = pull
        self.extra_pages = extra_pages or {}
        self.calls = []

    def __call__(self, args, partial_graphql=False):
        self.calls.append(args)
        if partial_graphql:
            return {"data": {"viewer": {"login": "me"}, "r0": {"pr": self.pull}}}
        assert args[:3] == ["--method", "GET", "--paginate"]
        route = args[3].split("?")[0]
        return [self.extra_pages.get(route, [])]


def post(identifier, at, body, author="else"):
    return {"id": identifier, "created_at": datetime.fromtimestamp(at, timezone.utc).isoformat(),
            "body": body, "user": {"login": author}}


class ReviewQueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.inbox = Path(self.temp.name) / "inbox.json"
        self.state = Path(self.temp.name) / "state.sqlite3"

    def put(self, rows):
        self.inbox.write_text(json.dumps({"rows": rows}))

    def test_strict_source_personal_notification_pr_only(self):
        self.put([alert(), alert(when=101), alert(reason="mention", when=99), alert(reason="mention", when=102),
                  alert(source="email"), alert(reason="team_mention"), alert(reason="assign"),
                  alert(url="https://github.com.evil.test/Org/Repo/pull/12"),
                  alert(url="https://github.com/Org/Repo/issues/12"), alert(url="https://github.com/Org/../pull/12"),
                  {**alert(url="https://github.com/Org/Repo/pull/11"), "activity": {"context": "Merged", "isComplete": True}}])
        self.assertEqual(candidates(self.inbox, 101), {TARGET: {"review_requested": 101, "mention": 102}})

    def test_checks_actual_signed_in_request_and_pins_change(self):
        def get(pull):
            return verified_reviews({TARGET: {"review_requested": 100}}, 101, read=GitHubFixture(pull))
        event = get(pr())[0]
        self.assertEqual({"id","url","number","viewer","reason","base_sha","head_sha","repository","draft"}, set(event))
        self.assertEqual(event["viewer"], "me")
        self.assertEqual(event["head_sha"], HEAD)
        self.assertEqual(get(pr(requester="ME"))[0]["id"], event["id"])
        self.assertNotEqual(get(pr(request_id="R2"))[0]["id"], event["id"])
        self.assertNotEqual(get(pr(head="a" * 40))[0]["id"], event["id"])
        draft = get(pr(isDraft=True))[0]
        self.assertNotEqual(draft["id"], event["id"])
        self.assertTrue(draft["draft"])
        self.assertNotEqual(get(pr(baseRefOid="3" * 40))[0]["id"], event["id"])
        for pull in (pr(requester="other"), pr(requester=None), pr(state="MERGED"), pr(state="CLOSED")):
            self.assertEqual(get(pull), [])

    def test_comment_tags_after_baseline_and_after_latest_response(self):
        route = "/repos/org/repo/issues/12/comments"
        def get(posts):
            gh = GitHubFixture(pr(requester=None), {route: posts})
            return verified_reviews({TARGET: {"mention": 110}}, 100, read=gh)
        self.assertEqual(get([post(1, 90, "@me"), post(2, 110, "team@me @me-other")]), [])
        event = get([post(3, 105, "@Me please review")])[0]
        self.assertEqual(event["reason"], "mention")
        self.assertEqual(get([post(3,105,"@Me please review"),post(4,108,"later unrelated reply")])[0], event)
        self.assertEqual(get([post(3,105,"@me"),post(4,108,"responded",author="me")]), [])
        self.assertNotEqual(get([post(3,105,"@me"),post(5,109,"@me look again")])[0]["id"], event["id"])

    def test_acknowledgement_survives_relaunch_and_active_head_must_match(self):
        self.put([alert()])
        gh = GitHubFixture(pr())
        def queue():
            return ReviewQueue(self.inbox,self.state,resolve=lambda targets,started: verified_reviews(targets,started,read=gh))
        first=queue()
        a=first.pending()[0]
        self.assertEqual(first.lookup(a["id"]), a)
        self.assertEqual(len(gh.calls), 2)
        self.assertIsNone(first.presented(a["id"]))
        self.assertFalse(first.acknowledge("unknown id"))
        self.assertTrue(first.acknowledge(a["id"]))
        self.assertTrue(first.acknowledge(a["id"]))
        other=queue()
        self.assertEqual(other.pending(), [])
        self.assertEqual(other.presented(a["id"]), a)
        self.put([alert(when=200)])
        gh.pull=pr(head="a"*40)
        newer=other.pending()[0]
        self.assertIsNone(other.lookup(a["id"]))
        self.assertNotEqual(newer["id"], a["id"])
        self.assertEqual(other.presented(a["id"])["head_sha"], HEAD)

    def test_withdrawn_request_with_unchanged_inbox_is_rechecked_before_read(self):
        self.put([alert()])
        gh = GitHubFixture(pr())
        queue = ReviewQueue(self.inbox, self.state,
                            resolve=lambda targets, started: verified_reviews(targets, started, read=gh))
        item = queue.pending()[0]
        gh.pull = pr(requester="someone-else")
        self.assertIsNone(queue.lookup(item["id"]))
        self.assertEqual(queue.pending(), [])

    def test_draft_decision_is_durable_and_not_inferred_from_old_ack(self):
        self.put([alert()])
        gh = GitHubFixture(pr())
        q = ReviewQueue(self.inbox, self.state, resolve=lambda targets, started: verified_reviews(targets, started, read=gh))
        first = q.pending()[0]["id"]
        def decision(rid):
            with closing(sqlite3.connect(self.state)) as db:
                return db.execute("SELECT state,destination FROM draft_decisions WHERE id=?", (rid,)).fetchone()
        self.assertFalse(q.resolve_draft(first, "dismissed"))
        self.assertTrue(q.acknowledge(first))
        self.assertIsNone(decision(first))
        dest = {"session": "example", "tab": "w1:t2"}
        self.assertTrue(q.acknowledge(first, "ready", dest))
        self.assertEqual(decision(first), ("ready", json.dumps(dest)))
        self.assertTrue(q.resolve_draft(first, "dismissed"))
        self.assertTrue(q.acknowledge(first, "ready", dest))
        self.assertEqual(decision(first)[0], "dismissed")
        self.assertTrue(q.resolve_draft(first, "posted"))
        self.assertTrue(q.resolve_draft(first, "dismissed"))
        self.assertEqual(decision(first)[0], "posted")

        self.put([alert(when=200)])
        gh.pull = pr(head="3"*40)
        second = q.pending()[0]["id"]
        self.assertTrue(q.acknowledge(second, "ready", dest))
        self.put([alert(when=300)])
        gh.pull = pr(head="4"*40)
        third = q.pending()[0]["id"]
        self.assertEqual(decision(second)[0], "superseded")
        self.assertTrue(q.acknowledge(second, "ready", dest))
        self.assertEqual(decision(second)[0], "superseded")
        self.assertTrue(q.acknowledge(third, "no_findings"))
        self.assertEqual(decision(third), ("no_findings", None))

    def test_github_failure_and_incomplete_reads_do_not_become_acknowledged(self):
        self.put([alert()])
        def failed(*args):
            raise ReviewError("GitHub unavailable")
        q=ReviewQueue(self.inbox,self.state,resolve=failed)
        with self.assertRaises(ReviewError):
            q.pending()
        q.resolve=lambda targets,started: verified_reviews(targets,started,read=GitHubFixture(pr()))
        self.assertEqual(len(q.pending()),1)


if __name__ == "__main__":
    unittest.main()
