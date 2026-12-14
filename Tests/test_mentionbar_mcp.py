import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"Resources"))
import mentionbar_mcp as mcp


RID = "a" * 64
ITEM = {"id": RID, "repository": "org/repo", "number": 1, "url": "https://github.com/org/repo/pull/1",
        "base_sha": "b"*40, "head_sha": "c"*40, "viewer": "person", "reason": "review_requested"}
DESTINATION = {"session": "default", "workspace": "w3", "tab": "w3:tV", "pane": "w3:pW",
               "terminal": "term_example", "claude_session": "00000000-0000-4000-8000-000000000005"}


class Queue:
    def __init__(self):
        self.done = False
        self.state, self.destination = None, None

    def pending(self):
        return [] if self.done else [ITEM]

    def lookup(self, rid):
        return ITEM if rid == RID and not self.done else None

    def acknowledge(self, rid, outcome=None, destination=None):
        self.done = rid == RID
        self.state, self.destination = outcome, destination
        return self.done

    def resolve_draft(self, rid, state):
        if self.done and rid == RID:
            self.state = state
            return True
        return False

    def presented(self, rid):
        return ITEM if self.done and rid == RID else None


class Wire:
    def __init__(self, channel=False, lock=None, queue=None):
        self.sent, self.writes = [], []
        self.event = threading.Event()
        def send(message):
            self.sent.append(message)
            if message.get("method") == "notifications/claude/channel":
                self.event.set()
        self.server = mcp.Server(queue or Queue(), send, channel=channel, lock_path=lock, interval=0.03,
                                 context=lambda *args: {"sample": "source"},
                                 prepare=lambda rid, body, item: SimpleNamespace(url=item["url"], actor=item["viewer"],
                                                                                head=item["head_sha"], body=body, draft=False),
                                 publish=self.publish, destination=lambda: DESTINATION)

    def publish(self, post):
        self.writes.append(post)
        return {"status": "posted"}

    def request(self, method, params=None, req_id=1):
        self.server.handle({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}})
        return self.sent[-1]

    def initialize(self, caps=None, version="2026-07-28"):
        result = self.request("initialize", {"protocolVersion": version, "capabilities": caps or {}})
        self.server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return result["result"]

    def call(self, name, **arguments):
        return self.request("tools/call", {"name": name, "arguments": arguments})

    def close(self):
        self.server.stop.set()
        if self.server.watcher:
            self.server.watcher.join(1)


class MCPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.lock = Path(self.temp.name)/"listener.lock"

    def wire(self, channel=False, queue=None):
        w = Wire(channel, self.lock, queue)
        self.addCleanup(w.close)
        return w

    def test_pull_mode_has_no_watcher_or_publish_capability(self):
        w = self.wire()
        self.assertIn("error", w.request("tools/list"))
        hello = w.initialize()
        self.assertEqual(hello["protocolVersion"], "2025-11-25")
        self.assertEqual(hello["capabilities"], {"tools": {}})
        self.assertIsNone(w.server.watcher)
        names = [t["name"] for t in w.request("tools/list")["result"]["tools"]]
        self.assertEqual(names, ["list_review_requests", "get_review_context", "acknowledge_review"])
        self.assertIn("error", w.call("post_review_feedback", request_id=RID, body="review"))
        self.assertIn("error", w.call("list_review_requests", repo="other"))
        self.assertTrue(w.call("get_review_context", request_id=RID, page=True)["result"]["isError"])
        self.assertTrue(w.call("get_review_context", request_id="not-an-id")["result"]["isError"])
        self.assertTrue(w.call("acknowledge_review", request_id=RID)["result"]["isError"])
        self.assertFalse(w.server.queue.done)
        self.assertFalse(w.call("get_review_context", request_id=RID)["result"]["isError"])
        self.assertFalse(w.call("acknowledge_review", request_id=RID)["result"]["isError"])
        self.assertIsNone(w.server.queue.state)
        self.assertEqual(json.loads(w.call("list_review_requests")["result"]["content"][0]["text"])["requests"], [])

    def test_only_presented_feedback_waiting_on_user_is_marked_ready(self):
        for outcome in ["ready", "no_findings"]:
            w = self.wire()
            w.initialize()
            self.assertTrue(w.call("acknowledge_review", request_id=RID, outcome=outcome)["result"]["isError"])
            w.call("get_review_context", request_id=RID)
            self.assertTrue(w.call("acknowledge_review", request_id=RID, outcome="unread")["result"]["isError"])
            self.assertFalse(w.call("acknowledge_review", request_id=RID, outcome=outcome)["result"]["isError"])
            self.assertEqual(w.server.queue.state, outcome)
            self.assertEqual(w.server.queue.destination, DESTINATION if outcome == "ready" else None)
            resumed = self.wire(queue=w.server.queue)
            resumed.initialize()
            self.assertFalse(resumed.call("acknowledge_review", request_id=RID, outcome="dismissed")["result"]["isError"])
            self.assertEqual(w.server.queue.state, "dismissed")

    def test_authenticated_push_occurs_once_and_second_session_stays_passive(self):
        w = self.wire(True)
        hello = w.initialize()
        self.assertEqual(hello["capabilities"]["experimental"], {"claude/channel": {}})
        self.assertTrue(w.event.wait(2))
        notice = next(m for m in w.sent if m.get("method") == "notifications/claude/channel")
        self.assertEqual(notice["params"]["meta"], {"event": "review_request", "request_id": RID})
        second = self.wire(True)
        second.initialize()
        self.assertTrue(second.event.wait(2))
        self.assertEqual(second.sent[-1]["params"]["meta"]["event"], "listener_status")
        w.close()
        self.assertEqual(sum(m.get("method") == "notifications/claude/channel" for m in w.sent), 1)
        self.assertFalse(w.server.queue.done)

    def test_post_requires_exact_positive_human_elicitation_and_can_resume(self):
        q = Queue()
        writer = self.wire(queue=q)
        writer.initialize()
        writer.call("get_review_context", request_id=RID)
        writer.call("acknowledge_review", request_id=RID)
        w = self.wire(True, q)
        w.initialize({"elicitation": {"form": {}}})
        body = "Review feedback\nSecond line."
        for confirmation, want in [
            ({"action": "cancel"}, False), ({"action": "decline", "content": {"confirm": True}}, False),
            ({"action": "accept", "content": {"confirm": "true"}}, False),
            ({"action": "accept", "content": {"confirm": False}}, False),
            ({"action": "accept", "content": {"confirm": True}}, True),
        ]:
            form = w.call("post_review_feedback", request_id=RID, body=body)
            self.assertEqual(form["method"], "elicitation/create")
            self.assertTrue(form["params"]["message"].endswith(body))
            self.assertIn(ITEM["url"], form["params"]["message"])
            self.assertIn(ITEM["head_sha"], form["params"]["message"])
            self.assertFalse(form["params"]["requestedSchema"]["properties"]["confirm"]["default"])
            self.assertEqual(w.writes, [])
            approved = {"jsonrpc": "2.0", "id": form["id"], "result": confirmation}
            w.server.handle(approved)
            w.server.handle(approved)
            self.assertEqual([p.body for p in w.writes], [body] if want else [])
            if want:
                self.assertEqual(q.state, "posted")
            elif confirmation.get("action") in ("decline", "cancel") or confirmation.get("content", {}).get("confirm") is False:
                self.assertEqual(q.state, "dismissed")

    def test_unsupported_client_and_cancelled_tool_never_publish(self):
        q = Queue()
        q.done = True
        w = self.wire(True, q)
        w.initialize({"elicitation": {"url": {}}})
        self.assertTrue(w.call("post_review_feedback", request_id=RID, body="Draft")["result"]["isError"])
        self.assertEqual(w.writes, [])
        w.close()
        w = self.wire(True, q)
        w.initialize({"elicitation": {}})
        form = w.call("post_review_feedback", request_id=RID, body="Draft")
        w.server.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}})
        w.server.handle({"jsonrpc": "2.0", "id": form["id"], "result": {"action": "accept", "content": {"confirm": True}}})
        self.assertEqual(w.writes, [])

    def test_context_reads_only_queued_pr_and_exposes_limits_and_revision_changes(self):
        paths = []
        pr = {"base_sha": ITEM["base_sha"], "head_sha": ITEM["head_sha"], "state": "open", "draft": False,
              "changed_files": 3002}
        def api(path, jq):
            paths.append(path)
            if "/files?" in path:
                return [{"patch_length": mcp.CHUNK+1, "patch_available": True, "patch": "snippet"}]*mcp.PAGE_SIZE
            return pr
        data = mcp.get_context(ITEM, 1, 0, api)
        self.assertEqual(data["next_page"], 2)
        self.assertEqual(data["next_patch_offset"], mcp.CHUNK)
        self.assertEqual(data["files_beyond_github_limit"], 2)
        self.assertTrue(all(p.startswith("repos/org/repo/pulls/1") for p in paths))
        pr["head_sha"] = "d"*40
        with self.assertRaises(mcp.ToolError):
            mcp.get_context(ITEM, 2, 0, api)
        with self.assertRaises(mcp.ToolError):
            mcp.get_context({**ITEM, "repository": "../repo"}, 1, 0, api)
