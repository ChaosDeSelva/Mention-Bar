import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location("claude_feed", Path(__file__).parents[1] / "Resources/claude_feed.py")
slack = importlib.util.module_from_spec(spec)
spec.loader.exec_module(slack)

END = "End of results - No more pages available."
USER = "U012ME"
TS = "1796909820.000123"


def result(text, context="", author="U012AUTHOR", count=1):
    return {"results": """# Search Results for:

## Messages (%s results)
### Result 1 of 1
Channel: #engineering (ID: C123)
From: Joan (ID: %s)  [user]
Time: 2026-12-10 00:17:00 UTC
Message_ts: %s
Permalink: [Link](https://example.slack.com/archives/C123/p%s)
Text:
> %s
Context after:
- From: Sam (ID: U234)
  Message_ts: 1796909830.000120
  > %s
---
""" % (count, author, TS, TS.replace(".", ""), text, context), "pagination_info": END}


class SlackTests(unittest.TestCase):
    def test_primary_text_requires_exact_identity_and_timestamp(self):
        page = result("Please review <@U012ME|Jo>.")
        rows, cursor = slack.parse_page(page, USER, 0)
        self.assertEqual(rows[0]["id"], "slack:C123:" + TS)
        self.assertEqual(rows[0]["detail"], "Please review @you.")
        self.assertIsNone(cursor)
        self.assertEqual(slack.parse_page(page, USER, float(TS) + 1)[0], [])
        self.assertEqual(slack.parse_page(result("Hi <@U012ME2>", "<@U012ME>"), USER, 0)[0], [])
        self.assertEqual(slack.parse_page(result("Hi <@U012ME>", author=USER), USER, 0)[0], [])

    def test_recognizes_empty_and_incomplete_results(self):
        self.assertEqual(slack.parse_page({"results": "# Search Results for: \n\nNo results found.",
                                          "pagination_info": END}, USER, 0), ([], None))
        for page in (result("Hi", count=2), dict(result("Hi"), pagination_info="More results unavailable")):
            with self.assertRaises(slack.FeedError):
                slack.parse_page(page, USER, 0)

    def test_reads_second_page_and_rejects_nonmatching_url(self):
        first = dict(result("Hi"), pagination_info="For the next page of results use cursor `abc123=`")
        second = result("<@U012ME>")
        test = self

        class Client:
            def call(self, name, args):
                if name == slack.TOOLS[0]:
                    return {"result": "User ID: U012ME\nUsername: test"}
                if "cursor" in args:
                    test.assertEqual(args["cursor"], "abc123=")
                    return second
                return first

        self.assertEqual(len(slack.fetch(Client(), 1770000000)), 1)
        wrong = result("<@U012ME>")
        wrong["results"] = wrong["results"].replace("example.slack.com", "example.invalid")
        with self.assertRaises(slack.FeedError):
            slack.parse_page(wrong, USER, 0)

    def test_direct_messages_use_primary_text_and_proven_participants(self):
        raw = "Could you review <https://github.com/acme/demo/pull/2|this PR>?"
        page = result(raw, "other person's message").copy()
        page["results"] = page["results"].replace("C123", "D123").replace(
            "From: Joan", "Participants: (ID: U012ME), (ID: U012AUTHOR)\nFrom: Joan", 1)
        rows, _ = slack.parse_page(page, USER, 0, direct=True)
        self.assertEqual(rows[0]["directMessage"], {"text": raw, "sender": "Joan", "senderID": "U012AUTHOR", "mentionsViewer": False})
        self.assertEqual(slack.parse_page(page, USER, 0)[0], [])
        tagged = dict(page, results=page["results"].replace(raw, "<@U012ME> " + raw))
        self.assertTrue(slack.parse_page(tagged, USER, 0)[0][0]["directMessage"]["mentionsViewer"])
        for body in (page["results"].replace("D123", "G123"),
                     page["results"].replace("U012ME),", "U012OTHER),"),
                     page["results"].replace("From: Joan (ID: U012AUTHOR)", "From: Me (ID: U012ME)"),
                     page["results"].replace("[user]", "[BOT]").replace("Text:", "Attachment:")):
            self.assertEqual(slack.parse_page(dict(page, results=body), USER, 0, direct=True)[0], [])
        self.assertEqual(slack.parse_page(page, USER, float(TS)+1, direct=True)[0], [])

    def test_tag_and_dm_results_share_one_alert_identity(self):
        body = result("<@U012ME> Please take a look.", count=1)
        body["results"] = body["results"].replace("C123","D123")
        class Client:
            calls = []
            def call(self, name, args):
                if name == slack.TOOLS[0]:
                    return {"result": "User ID: U012ME"}
                self.calls.append(args["filters"])
                return body
        client = Client()
        rows = slack.fetch(client, 0)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["directMessage"]["mentionsViewer"])
        self.assertTrue(any(s.startswith("is:dm ") for s in client.calls))


if __name__ == "__main__":
    unittest.main()
