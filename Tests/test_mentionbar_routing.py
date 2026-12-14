import json
import tempfile
import sys
from types import SimpleNamespace
import unittest
from types import SimpleNamespace
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from test_mentionbar_reviews import GitHubFixture, TARGET, alert, post, pr, verified_reviews
from mentionbar_herdr import NavigationError
from mentionbar_herdr_worker import worker_session_id
from mentionbar_mcp import Server, ToolError, tools_for
from mentionbar_post import PostError
from mentionbar_reviews import ReviewError, ReviewQueue
from mentionbar_routing import ReviewRouter, verify_graded_review


def dated(at, user="me"):
    return {"createdAt": post(1, at, "")["created_at"], "requestedReviewer": {"login": user}}


class Routing(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.queue = ReviewQueue(root/"inbox.json", root/"queue.sqlite3")
        self.gh = GitHubFixture(pr(timelineItems={"nodes": [dated(102)]}))
        self.inbox(alert(when=105))
        self.launched = []

        def resolve(targets, since, **kw):
            return verified_reviews(targets, since, read=self.gh, **kw)

        def launch(item):
            self.launched.append(item)
            return {"claude_session": worker_session_id(item["id"]), "tab": "tab1"}

        self.router = ReviewRouter(self.queue, resolve=resolve, launch=launch, clock=lambda: 100.4,
                                   is_open=lambda rid, dest: True, verify=Mock())

    def inbox(self, *rows):
        self.queue.inbox_path.write_text(json.dumps({"rows": rows}))

    def rows(self, sql):
        with closing(self.queue._open()) as db:
            return db.execute(sql).fetchall()

    def start(self):
        self.router.configure(True)
        self.assertEqual(self.router.dispatch()["launched"], 1)
        return self.launched[0]["id"]

    def test_cutoff_requires_new_dated_current_invitation_even_if_alert_refreshed(self):
        self.assertFalse(self.router.dispatch()["enabled"])
        self.assertEqual(self.router.configure(True)["since"], 101)
        self.router.clock = lambda: 500
        self.assertEqual(self.router.configure(True)["since"], 101)
        self.gh.pull["timelineItems"]["nodes"] = [dated(100), dated(499, "other")]
        self.assertEqual(self.router.dispatch()["launched"], 0)
        self.gh.pull["timelineItems"]["nodes"].append(dated(102))
        self.inbox(alert(when=100))
        self.assertEqual(self.router.dispatch()["launched"], 0)
        self.inbox(alert(when=105))
        self.assertEqual(self.router.dispatch()["launched"], 1)
        rid = self.launched[0]["id"]
        self.router.configure(False)
        with self.assertRaises(ReviewError):
            self.router.live(rid)
        self.assertEqual(self.router.configure(True)["since"], 500)
        self.assertEqual(self.router.dispatch()["launched"], 0)
        with self.assertRaises(ReviewError):
            self.router.live(rid)

    def test_pr_self_stale_mentions_and_team_reviews_do_not_launch(self):
        self.router.configure(True)
        self.gh.pull["author"] = {"login": "ME"}
        self.assertEqual(self.router.dispatch()["launched"], 0)
        self.gh.pull = pr(requester=None, timelineItems={"nodes":[]})
        self.inbox(alert(reason="mention", when=105))
        endpoint = "/repos/org/repo/issues/12/comments"
        self.gh.extra_pages[endpoint] = [post(11, 99, "@me"), post(12, 103, "@team")]
        self.assertEqual(self.router.dispatch()["launched"], 0)
        self.gh.extra_pages[endpoint].append(post(13, 104, "@me please look"))
        self.assertEqual(self.router.dispatch()["launched"], 1)
        self.assertEqual(self.launched[0]["reason"], "mention")

    def test_dedupes_distinct_heads_for_one_invitation_and_keeps_original_alert(self):
        rid = self.start()
        self.assertEqual(self.router.dispatch()["launched"], 0)
        self.gh.pull["headRefOid"] = "a"*40
        self.assertEqual(self.router.dispatch()["launched"], 0)
        self.assertEqual(self.rows("SELECT id FROM event_targets"), [(rid,)])
        self.assertEqual(self.rows("SELECT id FROM events"), [(rid,)])
        self.gh.pull["reviewRequests"]["nodes"][0]["id"] = "NEW"
        self.inbox(alert(when=105), alert(when=120))
        self.assertEqual(self.router.dispatch()["launched"], 1)
        self.assertNotEqual(self.launched[-1]["id"], rid)
        self.assertEqual(self.rows("SELECT json_extract(target,'$.alertID') FROM event_targets ORDER BY rowid"),
                         [("github:123:review_requested:105",), ("github:123:review_requested:120",)])

    def test_failed_launch_is_retryable_and_verified_launch_is_never_reopened(self):
        self.router.configure(True)
        launch = self.router.launch
        self.router.launch = Mock(side_effect=NavigationError("unavailable"))
        self.assertEqual(self.router.dispatch()["failed"], 1)
        self.assertEqual(self.rows("SELECT state FROM draft_decisions"), [("error",)])
        self.router.launch = launch
        self.assertEqual(self.router.dispatch()["launched"], 1)
        self.assertEqual(self.rows("SELECT state FROM draft_decisions"), [("reviewing",)])
        self.router.launch = Mock(side_effect=AssertionError("must not open again"))
        self.assertEqual(self.router.dispatch()["launched"], 0)

    def test_post_reconciles_after_invitation_was_cleared_without_a_second_write(self):
        rid = self.start()
        self.router.configure_auto_post(True)
        body, url = "Incorrect boundary in service.py:22.", self.launched[0]["url"]+"#pullrequestreview-3"
        publish = Mock(side_effect=PostError("disconnected"))
        with self.assertRaises(PostError):
            self.router.submit(rid, body, prepare=Mock(return_value=1), publish=publish)
        self.assertEqual(self.rows("SELECT phase,body FROM routed_reviews"), [("submitting", body)])
        self.assertEqual(self.rows("SELECT state FROM draft_decisions"), [("error",)])
        self.gh.pull["reviewRequests"]["nodes"] = []
        with self.assertRaises(ReviewError):
            self.router.submit(rid, "another body", prepare=Mock(), publish=publish)
        receipt = self.router.submit(rid, body, prepare=Mock(return_value=1), existing=lambda frozen: url,
                                     publish=publish)
        self.assertEqual(publish.call_count, 1)
        self.assertEqual(receipt["status"], "already_posted")
        self.assertEqual(self.rows("SELECT acknowledged,state FROM events JOIN draft_decisions USING(id)"), [(1,"posted")])

    def test_no_findings_and_stale_review_skip_publication(self):
        rid = self.start()
        self.router.no_findings(rid)
        with self.assertRaises(ReviewError):
            self.router.submit(rid, "late finding")
        self.assertEqual(self.rows("SELECT acknowledged,state FROM events JOIN draft_decisions USING(id)"),
                         [(1, "no_findings")])

    def test_auto_post_off_keeps_future_and_existing_held_reviews_in_their_tabs(self):
        self.assertFalse(self.router.status()["autoPost"])
        rid = self.start()
        body = "Check boundary in x.py:90."
        would_send = Mock(side_effect=AssertionError("unapproved publication"))
        self.assertEqual(self.router.submit(rid, body, publish=would_send)["status"], "draft_ready")
        self.assertEqual(self.rows("SELECT state FROM draft_decisions"), [("ready",)])
        self.router.configure_auto_post(True)
        self.assertEqual(self.router.dispatch()["launched"], 0)
        self.assertEqual(self.router.submit(rid, body, publish=would_send)["status"], "draft_ready")
        with self.assertRaises(ReviewError):
            self.router.submit(rid, "Changed draft", publish=would_send)
        self.assertEqual(self.rows("SELECT body,phase FROM routed_reviews"), [(body, "held")])
        would_send.assert_not_called()
        self.router.dismiss_held(rid)
        with self.assertRaises(ReviewError):
            self.router.submit(rid, body, publish=would_send)
        self.assertEqual(self.rows("SELECT state FROM draft_decisions"), [("dismissed",)])

    def test_disabling_while_preflight_runs_holds_the_body(self):
        rid = self.start()
        self.router.configure_auto_post(True)
        def prepare(*args):
            self.router.configure_auto_post(False)
            return object()
        publish = Mock()
        self.assertEqual(self.router.submit(rid, "Finding", prepare=prepare, publish=publish)["status"], "draft_ready")
        publish.assert_not_called()
        self.assertTrue(self.router.status()["enabled"])

    def test_disable_then_reenable_before_retry_keeps_failed_attempt_private(self):
        rid = self.start()
        self.router.configure_auto_post(True)
        publish = Mock(side_effect=PostError("rejected"))
        with self.assertRaises(PostError):
            self.router.submit(rid, "Finding", prepare=Mock(), publish=publish)
        self.router.configure_auto_post(False)
        self.router.configure_auto_post(True)
        self.assertEqual(self.router.submit(rid, "Finding", prepare=Mock(), existing=lambda x: None,
                                            publish=publish)["status"], "draft_ready")
        publish.assert_called_once()

    def test_lost_worker_is_marked_failed_without_creating_another_tab(self):
        rid = self.start()
        self.router.is_open = lambda rid, dest: False
        self.assertEqual(self.router.dispatch()["launched"], 0)
        self.assertEqual(self.rows("SELECT state FROM draft_decisions"), [("error",)])
        self.assertEqual(len(self.launched), 1)

    def test_worker_only_publishes_the_held_text_after_positive_local_confirmation(self):
        rid = self.start()
        item = self.launched[0]
        self.router.submit(rid, "A finding.")
        out = []
        server = Server(self.queue, out.append, worker=rid, router=self.router,
                        destination=lambda: {"claude_session": worker_session_id(rid)})
        frozen = SimpleNamespace(request_id=rid, body="A finding.", head=item["head_sha"],
                                 base=item["base_sha"], url=item["url"], actor=item["viewer"])
        def ask():
            server.call(1, {"name":"post_held_review", "arguments":{"request_id":rid}})
            return out[-1]["id"]
        with self.assertRaises(ToolError):
            ask()
        server.can_confirm = True
        saved = self.router.publish_held
        publish = Mock(return_value={"status":"posted","url":item["url"]+"#pullrequestreview-1"})
        with patch.object(self.router, "prepare_held", return_value=frozen), patch.object(
                self.router, "publish_held", lambda rid, frozen: saved(rid, frozen, publish=publish)):
            token = ask()
            self.assertIn("A finding.", out[-1]["params"]["message"])
            server.finish_confirmation(token, {"action":"decline"})
            self.assertEqual(self.rows("SELECT phase FROM routed_reviews"), [("held",)])
            publish.assert_not_called()
            token = ask()
            server.finish_confirmation(token, {"action":"accept","content":{}})
            publish.assert_called_once_with(frozen)
            self.assertEqual(self.rows("SELECT phase FROM routed_reviews"), [("posted",)])

    def test_worker_requires_session_match_and_all_pages_and_records_failed_context(self):
        rid = self.start()
        dest = {"claude_session": worker_session_id(rid)}
        context = Mock(side_effect=[{"next_page":2}, {"next_patch_offset":42}, {}, ToolError("stale diff")])
        out = []
        server = Server(self.queue, out.append, worker=rid, router=self.router, context=context,
                        destination=lambda: dest)
        def call(name, **extra):
            server.call(1, {"name":name, "arguments":{"request_id":rid, **extra}})
        self.assertEqual({t["name"] for t in tools_for(False, rid)},
                         {"get_review_context","acknowledge_review","submit_review_findings","post_held_review",
                          "get_graded_review","read_review_file","search_review_source"})
        with self.assertRaises(ToolError):
            call("submit_review_findings", body="Issue")
        with self.assertRaises(ToolError):
            call("get_review_context", request_id="a"*64)
        dest["claude_session"] = "other"
        with self.assertRaises(ToolError):
            call("get_review_context")
        dest["claude_session"] = worker_session_id(rid)
        call("get_review_context")
        call("get_review_context", page=2)
        with self.assertRaises(ToolError):
            call("submit_review_findings", body="Issue")
        call("get_review_context", page=2, patch_offset=42)
        with patch.object(self.router, "submit", return_value={"status":"posted"}) as submit:
            call("submit_review_findings", body="Issue")
            submit.assert_called_once_with(rid, "Issue")
        with self.assertRaises(ToolError):
            call("get_review_context")
        self.assertEqual(self.rows("SELECT state FROM draft_decisions"), [("error",)])

    def test_incomplete_evidence_blocks_clean_hold_and_publication(self):
        rid = self.start()
        self.router.verify.side_effect = ReviewError("Missing architecture rubric.")
        publish = Mock(side_effect=AssertionError("Incomplete evidence must stay local"))
        for enabled in (False, True):
            self.router.configure_auto_post(enabled)
            with self.assertRaisesRegex(ReviewError, "Missing architecture"):
                self.router.submit(rid, "Unsupported claim", publish=publish)
        with self.assertRaisesRegex(ReviewError, "Missing architecture"):
            self.router.no_findings(rid)
        self.assertEqual(self.rows("SELECT state FROM draft_decisions"), [("error",)])
        self.assertEqual(self.rows("SELECT acknowledged FROM events"), [(0,)])
        publish.assert_not_called()

    def test_only_exact_graded_public_feedback_can_be_submitted(self):
        rid = self.start()
        self.router.verify = verify_graded_review
        report = {"public_feedback":"Fix the dropped record in worker.py:20."}
        panel = SimpleNamespace(PanelError=ReviewError, require_panel=Mock(return_value=report))
        with patch.dict(sys.modules, {"mentionbar_review_panel":panel}):
            for extra in ("Architecture grade: B", "Please rerun the CI suite."):
                with self.assertRaisesRegex(ReviewError, "exact public_feedback"):
                    self.router.submit(rid, report["public_feedback"] + "\n" + extra)
            self.assertEqual(self.router.submit(rid, report["public_feedback"])["status"], "draft_ready")
            panel.require_panel.side_effect = ReviewError("A required review pass no longer matches this head.")
            with self.assertRaisesRegex(ReviewError, "this head"):
                self.router.prepare_held(rid, prepare=Mock())
            self.assertTrue(panel.require_panel.call_args.kwargs["refresh_evidence"])

    def test_grade_rechecked_immediately_before_publish(self):
        rid = self.start()
        self.router.configure_auto_post(True)
        self.router.verify.side_effect = [None, ReviewError("Could not confirm current evidence.")]
        publish = Mock(side_effect=AssertionError("Must not publish when revalidation fails"))
        with self.assertRaisesRegex(ReviewError, "current evidence"):
            self.router.submit(rid, "Finding", prepare=Mock(), publish=publish)
        self.assertTrue(self.router.verify.call_args.kwargs["refresh_evidence"])
        publish.assert_not_called()

    def test_failed_final_grade_check_releases_unattempted_github_receipt(self):
        rid = self.start()
        self.router.configure_auto_post(True)
        self.router.verify.side_effect = [None, ReviewError("CI evidence changed")]
        frozen = SimpleNamespace(actor_id="actor", pr_id="pr", request_id=rid, head="head", body="Finding")
        root = self.queue.state_path.parent
        with patch("mentionbar_post.SUPPORT", root), patch("mentionbar_post.GitHub"), \
                patch("mentionbar_post._snapshot", return_value=("actor","pr",None)), patch("mentionbar_post._submit") as send:
            with self.assertRaisesRegex(ReviewError,"CI evidence changed"):
                self.router.submit(rid, "Finding", prepare=Mock(return_value=frozen))
        send.assert_not_called()
        import sqlite3
        with closing(sqlite3.connect(root / "review-posts.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM posts").fetchone()[0], 0)
        self.assertEqual(self.rows("SELECT state FROM draft_decisions"), [("error",)])

    def test_worker_reports_private_grades_and_uses_only_its_pinned_source(self):
        rid = self.start()
        returned = []
        server = Server(self.queue, returned.append, worker=rid, router=self.router,
                        destination=lambda: {"claude_session":worker_session_id(rid)})
        def call(name, **args):
            server.call(1, {"name":name,"arguments":{"request_id":rid,**args}})
            return json.loads(returned[-1]["result"]["content"][0]["text"])
        report = {"public_feedback":"worker.py:20 loses the item.", "head":self.gh.pull["headRefOid"],
                  "passes":[{"dimension":"correctness","grade":"B","rationale":"The callback can be skipped.",
                             "checked":[{"path":"worker.py","line":20}]}],
                  "ci":{"status":"success","checks":[{"name":"Unit tests","conclusion":"success"}]}}
        self.router.verify.return_value = report
        panel = SimpleNamespace(PanelError=ReviewError, start_panel=Mock(return_value={"state":"running"}),
                                panel_status=Mock(side_effect=[{"state":"missing"},{"state":"complete","report":report},
                                                               {"state":"failed","error":"Missing trusted test rubric."}]))
        source = SimpleNamespace(read_source=Mock(return_value={"content":"line"}),
                                 search_source=Mock(return_value={"matches":[]}))
        with patch.dict(sys.modules, {"mentionbar_review_panel":panel,"mentionbar_review_source":source}), \
                patch("mentionbar_mcp.time.sleep"):
            display = call("get_graded_review")
            self.assertTrue(display["eligible"])
            self.assertEqual(display["report"], report)
            self.assertIn("Correctness · B", display["private_summary"])
            self.assertIn("worker.py:20", display["private_summary"])
            self.assertIn("Unit tests · success", display["private_summary"])
            self.assertEqual(call("read_review_file", path="worker.py", start_line=19, lines=3), {"content":"line"})
            item = source.read_source.call_args.args[0]
            self.assertEqual((item["id"], item["head_sha"]), (rid,self.gh.pull["headRefOid"]))
            self.assertEqual(call("search_review_source", query="emit", path_prefix="src/"), {"matches":[]})
            source.search_source.assert_called_once_with(item,"emit",path_prefix="src/")
            with self.assertRaisesRegex(ToolError,"inspected"):
                call("get_graded_review", evidence_paths=["untouched.py"])
            with self.assertRaises(ToolError):
                call("get_graded_review", request_id="e"*64)
            self.assertEqual(call("get_graded_review")["state"], "failed")
            self.assertEqual(panel.start_panel.call_count, 1)
            self.assertEqual(self.rows("SELECT state FROM draft_decisions"), [("error",)])

    def test_preexisting_held_draft_keeps_its_manual_confirmation_workflow(self):
        rid = self.start()
        self.router.submit(rid, "Previously held feedback.")
        with closing(self.router._db()) as db, db:
            db.execute("DELETE FROM graded_requests WHERE id=?", (rid,))
        self.router.verify.side_effect = AssertionError("Old manually held drafts predate graded reviews")
        proposed = SimpleNamespace(request_id=rid, body="Previously held feedback.", url=self.launched[0]["url"],
                                   head=self.launched[0]["head_sha"], base=self.launched[0]["base_sha"], actor="me")
        self.assertIs(self.router.prepare_held(rid, prepare=Mock(return_value=proposed)), proposed)
        receipt = {"status":"posted", "url":proposed.url+"#pullrequestreview-99"}
        self.assertEqual(self.router.publish_held(rid, proposed, publish=Mock(return_value=receipt)), receipt)


if __name__ == "__main__":
    unittest.main()
