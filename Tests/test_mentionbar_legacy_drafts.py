import json
from pathlib import Path
import sys
import tempfile
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Resources"))
from mentionbar_legacy_drafts import legacy_decisions


class OldSessionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "session.jsonl"
        self.destination = {"claude_session": "session", "tab": "w3:tV"}
        self.draft = "Proposed feedback for this change. " + "A concrete review finding with its source location. " * 3
        self.target = {"id": "known-event", "number": 12}
        self.add("assistant", [self.tool("get_review_context", "read")])

    def add(self, role, content, **options):
        row = {"type": role, "sessionId": "session", "uuid": "test-id", "timestamp": "2026-01-01T12:00:00Z",
               "message": {"role": role, "content": content}, **options}
        with self.path.open("a") as stream:
            stream.write(json.dumps(row) + "\n")

    def tool(self, name, key):
        return {"type": "tool_use", "name": "mcp__mentionbar__" + name, "id": key,
                "input": {"request_id": self.target["id"]}}

    def result(self, key, data):
        self.add("user", [{"type": "tool_result", "tool_use_id": key,
                           "content": [{"type": "text", "text": json.dumps(data)}]}])

    def acknowledge(self):
        self.add("assistant", [self.tool("acknowledge_review", "ack")])
        self.result("ack", {"acknowledged": True, "posted": False})

    def waiting(self):
        self.add("assistant", [{"type": "text", "text": self.draft}], uuid="draft-id")
        self.acknowledge()
        self.add("assistant", [{"type": "text", "text": "Post this draft as a comment review on pull request 12?"}])

    def read(self, **kwargs):
        return legacy_decisions([self.target], source=(self.path, self.destination), **kwargs)

    def test_ready_requires_accepted_ack_review_and_question(self):
        self.add("assistant", [{"type": "text", "text": self.draft}])
        self.add("assistant", [self.tool("acknowledge_review", "ack")])
        self.add("assistant", [{"type": "text", "text": "Would you like me to post it?"}])
        self.assertEqual(self.read(), {})
        self.result("ack", {"acknowledged": True, "posted": False})
        self.assertIn(self.target["id"], self.read())

    def test_ignores_no_findings_and_other_session_output(self):
        self.acknowledge()
        self.add("assistant", [{"type": "text", "text": "No findings. Nothing to post."}])
        self.add("assistant", [{"type": "text", "text": self.draft + "\nPost it?"}], sessionId="other")
        self.add("assistant", [{"type": "text", "text": self.draft + "\nPost it?"}], isSidechain=True)
        self.add("user", [{"type": "tool_result", "tool_use_id": "other", "content": "Post it?"}])
        self.assertEqual(self.read(), {})

    def test_exact_previous_draft_and_decision(self):
        self.waiting()
        ready = self.read()[self.target["id"]]
        self.assertEqual(ready["message_uuid"], "draft-id")
        self.assertEqual(ready["destination"], self.destination)
        self.assertNotIn("text", ready)
        self.assertEqual(self.read(include_text=True)[self.target["id"]]["text"], self.draft)
        self.add("user", "Don't post it.", isMeta=True)
        self.assertIn(self.target["id"], self.read())
        self.add("user", "Don't post it.")
        self.assertEqual(self.read(), {})

    def test_confirmation_cancel_or_post_clears_offer(self):
        for result in ({"posted": False}, {"status": "posted"}, {"status": "already_posted"}):
            with self.subTest(result=result):
                self.waiting()
                self.add("assistant", [self.tool("post_review_feedback", "post")])
                self.result("post", result)
                self.assertEqual(self.read(), {})

    def test_finds_offer_and_draft_in_one_text(self):
        self.acknowledge()
        self.add("assistant", [{"type": "text", "text": self.draft + "\n\nShould I post it?"}], uuid="one")
        self.assertEqual(self.read()[self.target["id"]]["message_uuid"], "one")
