import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location("claude_feed", Path(__file__).parents[1] / "Resources/claude_feed.py")
feed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(feed)


class Client:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    def call(self, method, args):
        self.calls.append((method, dict(args)))
        return next(self.responses)


CHANNEL = "C123"
PARENT = "1800000000.000010"
ALERT = "1800000000.000020"
AFTER = "1800000000.000030"
SLACK_URL = "https://example.slack.com/archives/C123/p1800000000000020?thread_ts=" + PARENT
SLACK_ROW = {"id": "slack:C123:" + ALERT, "url": SLACK_URL, "date": float(ALERT)}
LINEAR_URL = "https://linear.app/workspace/issue/ABC-5"
ANCHOR = "00000000-0000-0000-0000-000000000001"


def header(author, ts):
    return f"From: A Person <person@example.com> ({author})\nTime: 2027-01-15 12:00:00 UTC\nMessage TS: {ts}\nBody\n"


def slack_page(author, last_page=True):
    messages = ("=== THREAD PARENT MESSAGE ===\n" + header("UME", PARENT)
                + "=== THREAD REPLIES (2 total) ===\n--- Reply 1 of 2 ---\n" + header("UOTHER", ALERT)
                + "--- Reply 2 of 2 ---\n" + header(author, AFTER))
    return {"messages": messages, "pagination_info": "There are no more messages in this thread." if last_page else "Next page available"}


def comment(identifier, author, when, parent=None):
    return {"id": identifier, "createdAt": when, "author": {"id": author, "name": author}, "parentId": parent}


class ActivityTests(unittest.TestCase):
    def test_slack_only_replies_after_the_mention_count(self):
        actual = feed.slack_thread(Client(slack_page("UME")), SLACK_ROW, "UME")
        self.assertTrue(actual["complete"])
        self.assertEqual(len(actual["actions"]), 1)
        self.assertEqual(actual["actions"][0]["date"], float(AFTER))
        self.assertEqual(actual["actions"][0]["url"], "https://example.slack.com/archives/C123/p1800000000000030")
        self.assertEqual(feed.slack_thread(Client(slack_page("UOTHER")), SLACK_ROW, "UME")["actions"], [])

    def test_slack_partial_and_wrong_threads_cannot_prove_absence(self):
        self.assertFalse(feed.slack_thread(Client(slack_page("UOTHER", False)), SLACK_ROW, "UME")["complete"])
        response = slack_page("UME")
        response["messages"] = response["messages"].replace(ALERT, "1800000000.000015")
        self.assertEqual(feed.slack_thread(Client(response), SLACK_ROW, "UME"), {"complete": False})

    def test_slack_second_page_rechecks_parent_and_validates_page_count(self):
        page1 = {"messages": "=== THREAD PARENT MESSAGE ===\n" + header("UOTHER", PARENT)
                 + "=== THREAD REPLIES (1 total) ===\n--- Reply 1 of 1 ---\n" + header("UOTHER", ALERT),
                 "pagination_info": "There are more messages in this thread. To view the next page, use cursor: `next`\n"}
        page2 = {"messages": "=== THREAD PARENT MESSAGE ===\n" + header("UOTHER", PARENT)
                 + "=== THREAD REPLIES (1 total) ===\n--- Reply 1 of 1 ---\n" + header("UME", AFTER),
                 "pagination_info": "There are no more messages in this thread.\n"}
        client = Client(page1, page2)
        result = feed.slack_thread(client, SLACK_ROW, "UME")
        self.assertEqual(client.calls[1][1]["cursor"], "next")
        self.assertTrue(result["complete"])
        self.assertEqual(len(result["actions"]), 1)
        page2["messages"] = page2["messages"].replace("(1 total)", "(0 total)")
        self.assertFalse(feed.slack_thread(Client(page1, page2), SLACK_ROW, "UME")["complete"])

    def test_exact_linear_review_lookup(self):
        url = "https://linear.app/workspace/review/slug"
        github = "https://github.com/org/repo/pull/42"
        client = Client({"url": github})
        self.assertEqual(feed.linear_thread(client, {"url": url}, {}), {"complete": False, "pullRequest": github})
        self.assertEqual(client.calls, [("get_diff", {"urlOrId": url})])

    def test_linear_comments_confirm_author_time_and_thread(self):
        url = LINEAR_URL + "#comment-" + ANCHOR
        row = {"url": url, "date": 100}
        comments = [comment(ANCHOR, "other", "1970-01-01T00:01:40Z"),
                    comment("before", "me", "1970-01-01T00:00:20Z", ANCHOR),
                    comment("match", "me", "1970-01-01T00:03:00Z", ANCHOR),
                    comment("elsewhere", "me", "1970-01-01T00:04:00Z"),
                    comment("somebody", "other", "1970-01-01T00:05:00Z", ANCHOR),
                    {**comment("bot", "agent", "1970-01-01T00:06:00Z", ANCHOR), "onBehalfOf": {"id": "me"}}]
        client = Client({"comments": comments[:2], "hasNextPage": True, "cursor": "next"},
                        {"comments": comments[2:], "hasNextPage": False})
        result = feed.linear_thread(client, row, {"id": "me"})
        self.assertTrue(result["complete"])
        self.assertEqual([(x["actor"], x["isBot"]) for x in result["actions"]], [("me", False), ("agent", True)])
        self.assertEqual(client.calls[1][1]["cursor"], "next")
        self.assertFalse(feed.linear_thread(Client({"comments": [], "hasNextPage": False}), row, {"id": "me"})["complete"])


if __name__ == "__main__":
    unittest.main()
