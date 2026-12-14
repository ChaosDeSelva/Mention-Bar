import json
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Resources"))
import mentionbar_draft_status as status
from mentionbar_reviews import ReviewQueue
from mentionbar_routing import ReviewRouter


ROUTE = {"session": "main", "workspace": "reviews", "tab": "t1", "pane": "p1", "terminal": "terminal-1",
         "claude_session": "00000000-0000-4000-8000-000000000003"}


class DraftStatusTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.queue = ReviewQueue(self.root / "inbox.json", self.root / "review-listener.sqlite3")
        self.posts = self.root / "review-posts.sqlite3"
        mocked = patch.object(status.mentionbar_legacy_drafts, "live_source", return_value=None)
        self.source = mocked.start()
        self.addCleanup(mocked.stop)

    def add(self, number=12, viewer="me", token="a", **changes):
        rid = token * 64
        target = {"id": rid, "url": f"https://github.com/org/repo/pull/{number}", "number": number,
                  "repository": "org/repo", "viewer": viewer, "head_sha": "0" * 40, "base_sha": "1" * 40,
                  "draft": False, **changes}
        with closing(self.queue._open()) as db, db:
            db.execute("INSERT INTO events(id) VALUES (?)", (rid,))
            db.execute("INSERT INTO event_targets VALUES (?,?)", (rid, json.dumps(target)))
        return rid

    def receipt(self, rid, url):
        with closing(sqlite3.connect(self.posts)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS posts (request TEXT PRIMARY KEY, target TEXT, digest TEXT, url TEXT)")
            db.execute("INSERT OR REPLACE INTO posts VALUES (?,'example','digest',?)", (rid, url))

    def drafts(self):
        return status.snapshot(self.root)["drafts"]

    def test_readonly_snapshot_missing_store_and_legacy_schema(self):
        self.assertEqual(self.drafts(), [])
        self.assertEqual(list(self.root.iterdir()), [])
        first = self.add()
        self.queue.acknowledge(first)
        with closing(self.queue._open()) as db, db:
            db.execute("DROP TABLE draft_decisions")
        before = self.queue.state_path.read_bytes()
        self.assertEqual(self.drafts(), [])
        self.assertEqual(self.queue.state_path.read_bytes(), before)
        self.assertFalse(self.posts.exists())

    def test_ready_and_dismissal_across_reads_and_jumps(self):
        rid = self.add()
        self.queue.acknowledge(rid, "ready", ROUTE)
        self.assertEqual(self.drafts(), [{"id": rid, "url": "https://github.com/org/repo/pull/12", "viewer": "me",
                                          "head": "0" * 40, "base": "1" * 40, "isDraft": False,
                                          "inHerdr": True, "state": "ready", "isLatest": True}])
        with patch.object(status.mentionbar_herdr, "jump", return_value={"ok": True}) as navigate:
            self.assertEqual(status.jump(rid, self.root), {"ok": True})
            navigate.assert_called_once_with({**ROUTE, "number": 12})
            self.queue.resolve_draft(rid, "dismissed")
            self.assertEqual(self.drafts(), [])
            with self.assertRaises(status.mentionbar_herdr.NavigationError):
                status.jump(rid, self.root)
            self.assertEqual(navigate.call_count, 1)

    def test_new_revision_hides_old_even_if_new_request_is_unacknowledged(self):
        old = self.add()
        other = self.add(viewer="colleague", token="b")
        self.queue.acknowledge(old, "ready", ROUTE)
        self.queue.acknowledge(other, "ready", ROUTE)
        self.add(viewer="ME", token="c", head_sha="9" * 40, url="https://github.com/Org/Repo/pull/12")
        self.assertEqual([row["id"] for row in self.drafts()], [other])
        with self.assertRaises(status.mentionbar_herdr.NavigationError):
            status.jump(old, self.root)

    def test_only_matching_receipt_proves_a_post_and_preserves_conversation(self):
        rid = self.add()
        self.queue.acknowledge(rid, "ready", ROUTE)
        self.receipt(rid, None)
        self.assertEqual(self.drafts(), [])
        self.receipt(rid, "https://github.com/org/repo/pull/99#pullrequestreview-10")
        self.assertEqual(self.drafts(), [])
        self.receipt(rid, "https://github.com/Org/Repo/pull/12#pullrequestreview-10")
        self.assertEqual(self.drafts()[0]["state"], "posted")
        with patch.object(status.mentionbar_herdr, "jump", return_value={"ok": True}) as navigate:
            self.assertEqual(status.jump(rid, self.root), {"ok": True})
            navigate.assert_called_once_with({**ROUTE, "number": 12})

    def test_rerequest_preserves_finished_alerts_and_opens_each_original_tab(self):
        first_alert, second_alert = "github:11:review_requested:100", "github:11:review_requested:200"
        first = self.add(alertID=first_alert)
        second = self.add(token="b", alertID=second_alert)
        routes = [ROUTE, {**ROUTE, "tab": "t2", "pane": "p2", "terminal": "terminal-2",
                          "claude_session": "00000000-0000-4000-8000-000000000004"}]
        self.queue.acknowledge(second, "no_findings", routes[1])
        self.queue.acknowledge(first, "ready", routes[0])
        self.assertEqual([r["id"] for r in self.drafts()], [second])
        self.receipt(first, "https://github.com/org/repo/pull/12#pullrequestreview-10")
        rows = self.drafts()
        self.assertEqual([(r["id"], r["alertID"], r["state"], r["isLatest"]) for r in rows],
                         [(second, second_alert, "no_findings", True), (first, first_alert, "posted", False)])
        with patch.object(status.mentionbar_herdr, "jump", return_value={"ok": True}) as navigate:
            for rid, route in zip((first, second), routes):
                status.jump(rid, self.root)
                navigate.assert_called_with({**route, "number": 12})

    def test_only_undecided_legacy_items_can_inherit_live_draft(self):
        rid, clean = self.add(), self.add(13, token="d")
        self.queue.acknowledge(rid)
        self.queue.acknowledge(clean, "no_findings")
        transcript = self.root / "live.jsonl"
        transcript.touch()
        self.source.return_value = (transcript, ROUTE)
        with patch.object(status.mentionbar_legacy_drafts, "legacy_decisions",
                          return_value={rid: {"state": "ready", "destination": ROUTE}}) as read:
            result = status.snapshot(self.root)
            self.assertEqual({row["id"]: row["state"] for row in result["drafts"]}, {rid: "ready", clean: "no_findings"})
            self.assertIn(str(transcript), result["watchPaths"])
            targets = read.call_args.args[0]
            self.assertEqual([target["id"] for target in targets], [rid])
            read.return_value = {}
            self.assertEqual([row["id"] for row in self.drafts()], [clean])

    def test_worker_activity_with_and_without_a_dedicated_tab(self):
        rid = self.add()
        with closing(self.queue._open()) as db:
            for state, expected in (("reviewing", "reviewing"), ("error", "failed"), ("no_findings", "no_findings")):
                with self.subTest(state=state):
                    with db:
                        db.execute("INSERT OR REPLACE INTO draft_decisions VALUES (?,?,?,1)", (rid, state, json.dumps(ROUTE)))
                    self.assertEqual(self.drafts()[0]["state"], expected)
                    self.assertTrue(self.drafts()[0]["inHerdr"])
                    with patch.object(status.mentionbar_herdr, "jump", return_value={"ok": True}):
                        self.assertEqual(status.jump(rid, self.root), {"ok": True})
            with db:
                db.execute("UPDATE draft_decisions SET destination=NULL")
        self.assertFalse(self.drafts()[0]["inHerdr"])
        with self.assertRaises(status.mentionbar_herdr.NavigationError):
            status.jump(rid, self.root)

    def test_posting_toggle_and_restart_preserve_worker_draft_and_its_tab(self):
        from mentionbar_herdr_worker import worker_session_id
        from mentionbar_mcp import Server

        rid = "c" * 64
        alert = "github:22:review_requested:110"
        route = {**ROUTE, "claude_session": worker_session_id(rid)}
        url = "https://github.com/org/repo/pull/12"
        item = {"id": rid, "url": url, "repository": "org/repo", "number": 12, "viewer": "me",
                "base_sha": "1"*40, "head_sha": "2"*40, "draft": False, "reason": "review_requested",
                "invitation": "verified-personal-invitation", "alertID": alert}
        self.queue.inbox_path.write_text(json.dumps({"rows": [{"id": alert, "url": url, "source": "github"}]}))
        launch = Mock(return_value=route)
        def router():
            return ReviewRouter(self.queue, resolve=lambda selected, *args, **kw: [item] if selected else [],
                                launch=launch, clock=lambda: 100, verify=Mock())
        first = router()
        first.configure(True)
        first.configure_auto_post(True)
        self.assertEqual(first.dispatch()["launched"], 1)
        self.assertEqual(self.drafts()[0]["state"], "reviewing")
        first.configure_auto_post(False)
        publish = Mock(side_effect=AssertionError("Posting a held review is not authorized"))
        body = "Fix the boundary in parser.py:14."
        replies = []
        worker = Server(self.queue, replies.append, router=first, worker=rid, destination=lambda: route,
                        context=lambda item, page, offset: {"next_page": None})
        worker.call(1, {"name": "get_review_context", "arguments": {"request_id": rid}})
        submit = first.submit
        with patch.object(first, "submit", side_effect=lambda rid, text: submit(
                rid, text, prepare=Mock(), existing=Mock(return_value=None), publish=publish)):
            worker.call(2, {"name": "submit_review_findings", "arguments": {"request_id": rid, "body": body}})
        result = json.loads(replies[-1]["result"]["content"][0]["text"])
        self.assertEqual(result["status"], "draft_ready")
        self.assertFalse(result["posted"])
        self.assertEqual([(r["alertID"], r["state"]) for r in self.drafts()], [(alert, "ready")])
        restarted = router()
        self.assertTrue(restarted.status()["enabled"])
        self.assertFalse(restarted.status()["autoPost"])
        restarted.configure_auto_post(True)
        with patch.object(restarted, "submit", side_effect=AssertionError("Dispatcher replayed a held draft")):
            self.assertEqual(restarted.dispatch()["launched"], 0)
        # A worker may retry a completed tool invocation after its client disconnects.
        again = restarted.submit(rid, body, prepare=Mock(), existing=Mock(return_value=None), publish=publish)
        self.assertEqual(again["status"], "draft_ready")
        publish.assert_not_called()
        launch.assert_called_once()
        with closing(self.queue._open()) as db:
            self.assertEqual(db.execute("SELECT phase,body FROM routed_reviews WHERE id=?", (rid,)).fetchone(),
                             ("held", body))
        with patch.object(status.mentionbar_herdr, "jump", return_value={"ok": True}) as navigate:
            self.assertEqual(status.jump(rid, self.root), {"ok": True})
            navigate.assert_called_once_with({**route, "number": 12})
