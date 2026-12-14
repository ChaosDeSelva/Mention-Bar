import importlib.util
import imaplib
from pathlib import Path
import ssl
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("gmail_imap", Path(__file__).parents[1] / "Resources/gmail_imap.py")
imap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(imap)

ACCOUNT = "janedoe@gmail.com"
PASSWORD = "aaaa bbbb cccc dddd"
REQUEST = {"mode": "fetch", "address": ACCOUNT, "password": PASSWORD, "since": 1796900000}


def record(uid, to=ACCOUNT, sender="Name <from@example.org>", flags="", date="10-Dec-2026 12:34:56 +0000"):
    first = '{} (BODY[HEADER.FIELDS (TO FROM SUBJECT)] {{123}}'.format(uid).encode()
    headers = ("To: " + to + "\r\nFrom: " + sender + "\r\n"
               "Cc: " + ACCOUNT + "\r\nSubject: =?utf-8?q?Review_=E2=9C=93?=\r\n\r\n").encode()
    trailer = ' X-GM-THRID 253 FLAGS ({}) UID {} INTERNALDATE "{}" X-GM-MSGID {})'.format(
        flags, uid, date, 1000 + uid).encode()
    return [(first, headers), trailer]


class Mail:
    def __init__(self):
        self.calls = []
        self.records = {}
        self.still_present = b""
        self.reject_login = False

    def connect(self, host, port, ssl_context, timeout):
        assert host == "imap.gmail.com" and port == 993 and 0 < timeout <= 60
        assert ssl_context.check_hostname and ssl_context.verify_mode == ssl.CERT_REQUIRED
        return self

    def login(self, address, password):
        self.calls.append("login")
        if self.reject_login:
            raise imaplib.IMAP4.error("untrusted server echo: " + password)
        assert address == ACCOUNT and password == PASSWORD.replace(" ", "")
        return "OK", []

    def select(self, mailbox, readonly):
        assert readonly and mailbox == "INBOX"
        self.calls.append("EXAMINE")
        return "OK", []

    def uid(self, verb, *args):
        self.calls.append((verb, args))
        if verb == "SEARCH":
            if args[1] == "UID":
                return "OK", [self.still_present]
            assert args == (None, "UNSEEN", "X-GM-RAW", '"after:1796899999"')
            return "OK", [b" ".join(str(n).encode() for n in self.records)]
        assert verb == "FETCH"
        ids, fields = args
        assert fields == "(UID X-GM-MSGID X-GM-THRID FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS (TO FROM SUBJECT)])"
        rows = []
        for uid in ids.split(b","):
            rows.extend(self.records[int(uid)])
        return "OK", rows or [None]

    def logout(self):
        self.calls.append("logout")


class GmailIMAPTests(unittest.TestCase):
    def test_reply_history_examines_all_mail_and_batches_thread_headers(self):
        class AllMail(Mail):
            def list(self):
                return "OK", [b'(\\Inbox) "/" INBOX', b'(\\HasNoChildren \\All) "/" "[Gmail]/Tous les messages"']

            def select(self, mailbox, readonly):
                assert readonly and mailbox == b'"[Gmail]/Tous les messages"'
                return "OK", []

            def uid(self, verb, *args):
                self.calls.append((verb, args))
                if verb == "SEARCH":
                    assert args == (None, "OR", "X-GM-THRID", "253", "X-GM-THRID", "254")
                    return "OK", [b"1 2"]
                assert verb == "FETCH"
                ids, fields = args
                assert "BODY.PEEK[HEADER.FIELDS " in fields and "REFERENCES" in fields
                uid = int(ids)
                records = record(uid)
                labels = b'"Team \\Sent project"' if uid == 1 else b'\\Sent \\Draft'
                records[-1] = records[-1][:-1] + b' X-GM-LABELS (' + labels + b'))'
                return "OK", records

        mail = AllMail()
        with patch.object(imap, "BATCH_SIZE", 1):
            threads = imap.handle(dict(REQUEST, mode="activities", threads=["fd", "fe"]), mail.connect)["threads"]
        self.assertEqual(threads["fe"], [])
        self.assertEqual([(m["id"], m["sent"], m["draft"]) for m in threads["fd"]],
                         [("3e9", False, False), ("3ea", True, True)])
        self.assertEqual(mail.calls[-1], "logout")

    def test_reply_history_leaves_unreadable_groups_unknown(self):
        class VanishedMail:
            def uid(self, verb, *args):
                return ("OK", [b"123"]) if verb == "SEARCH" else ("OK", [None])

        self.assertEqual(imap.activity_threads(VanishedMail(), ["fd"]), {})
        with self.assertRaises(imap.FeedError):
            imap.activity_threads(VanishedMail(), ["fd) SEARCH ALL"])

    def test_verify_uses_tls_and_readonly_inbox(self):
        mail = Mail()
        self.assertEqual(imap.handle(dict(REQUEST, mode="verify"), mail.connect), {"ok": True})
        self.assertEqual(mail.calls, ["login", "EXAMINE", "logout"])

    def test_personal_recipient_headers_dates_flags_batches_and_stable_gmail_links(self):
        mail = Mail()
        mail.records = {1: record(1, '"Jane, Q" <jane.doe+work@googlemail.com>'),
                        2: record(2, sender="Jane.Doe+from@gmail.com"),
                        3: record(3, to="Another <other@example.org>"),
                        4: record(4, flags="\\Seen"),
                        5: record(5, date="01-Dec-2026 12:34:56 +0000")}
        with patch.object(imap, "BATCH_SIZE", 2):
            results = imap.handle(REQUEST, mail.connect)["mentions"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], "gmail:janedoe@gmail.com:3e9")
        self.assertEqual(results[0]["title"], "Review ✓")
        self.assertEqual(results[0]["detail"], "Direct email · Name <from@example.org>")
        self.assertEqual(results[0]["url"], "https://mail.google.com/mail/u/?authuser=janedoe%40gmail.com#inbox/fd")
        self.assertEqual(results[0]["date"], 1796906096)
        self.assertEqual(sum(isinstance(cmd, tuple) and cmd[0] == "FETCH" for cmd in mail.calls), 3)
        self.assertEqual(mail.calls[-1], "logout")

    def test_missing_uid_checked_for_expunge_and_partial_response_fails(self):
        mail = Mail()
        mail.records = {1: record(1), 2: []}
        self.assertEqual(len(imap.handle(REQUEST, mail.connect)["mentions"]), 1)
        mail.still_present = b"2"
        with self.assertRaisesRegex(imap.FeedError, "incomplete"):
            imap.handle(REQUEST, mail.connect)
        self.assertEqual(mail.calls[-1], "logout")

    def test_auth_errors_omit_credentials_and_reject_control_characters(self):
        mail = Mail()
        mail.reject_login = True
        with self.assertRaises(imap.FeedError) as denied:
            imap.handle(REQUEST, mail.connect)
        self.assertNotIn(PASSWORD.replace(" ", ""), str(denied.exception))
        self.assertNotIn(ACCOUNT, str(denied.exception))
        with self.assertRaises(imap.FeedError):
            imap.handle(dict(REQUEST, address="bad@example.com\r\n"), mail.connect)
        with self.assertRaises(imap.FeedError):
            imap.handle(dict(REQUEST, password="wrong"), mail.connect)


if __name__ == "__main__":
    unittest.main()
