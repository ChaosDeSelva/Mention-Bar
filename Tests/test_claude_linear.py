import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location("claude_feed", Path(__file__).parents[1] / "Resources/claude_feed.py")
feed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(feed)


def row(identifier, category, event, minute):
    return {"id": identifier, "category": category, "type": event, "title": "A notification",
            "subtitle": "Description", "url": "https://linear.app/example/issue/ABC-123",
            "createdAt": "2026-01-01T00:{:02d}:00.000Z".format(minute)}


class Client:
    def __init__(self, pages):
        self.pages = iter(pages)
        self.calls = []

    def call(self, name, args):
        self.calls.append((name, dict(args)))
        return next(self.pages)


class LinearTests(unittest.TestCase):
    def test_paginates_and_filters_the_personal_inbox(self):
        client = Client([
            {"notifications": [row("a", "mentions", "issueMention", 8),
                               row("b", "reviews", "pullRequestReviewRequested", 7),
                               row("c", "reviews", "pullRequestChangesRequested", 6),
                               row("d", "reviews", "pullRequestCommented", 5)],
             "cursor": "next", "hasNextPage": True},
            {"notifications": [row("e", "assignments", "issueAssignedToYou", 4),
                               row("f", "assignments", "documentSharedWithYou", 3),
                               row("g", "reviews", "pullRequestReviewRerequested", 2),
                               row("h", "mentions", "issueMention", 0)], "cursor": "older", "hasNextPage": True}
        ])
        since = 1767225660  # 2026-01-01T00:01:00Z
        result = feed.linear_fetch(client, since)
        self.assertEqual([r["id"] for r in result], ["linear:a", "linear:b", "linear:e", "linear:f", "linear:g"])
        self.assertEqual(result[0]["url"], "https://linear.app/example/issue/ABC-123")
        self.assertEqual(client.calls[-1], ("get_notifications", {"limit": 50, "cursor": "next"}))

    def test_rejects_partial_pages_and_untrusted_links(self):
        notification = row("a", "mentions", "issueMention", 8)
        page = {"notifications": [notification], "cursor": "loop", "hasNextPage": True}
        with self.assertRaises(feed.FeedError):
            feed.linear_fetch(Client([page, page]), 0)
        with self.assertRaises(feed.FeedError):
            feed.linear_fetch(Client([{**page, "notifications": []}]), 0)
        for url in ["https://linear.app.example.com/malicious", "file:///tmp/x"]:
            with self.assertRaises(feed.FeedError):
                feed.linear_fetch(Client([{"notifications": [{**notification, "url": url}], "hasNextPage": False}]), 0)

    def test_empty_inbox_is_a_successful_check(self):
        self.assertEqual(feed.linear_fetch(Client([{"notifications": [], "hasNextPage": False}]), 0), [])
