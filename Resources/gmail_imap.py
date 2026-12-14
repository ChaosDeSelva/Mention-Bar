"""Gmail IMAP reader. Requests and responses travel over the parent app's pipes."""
import contextlib
from email import policy
from email.parser import BytesHeaderParser
from email.utils import getaddresses, parsedate_to_datetime
import imaplib
import json
import math
import re
import ssl
import sys
from urllib.parse import urlencode


HOST = "imap.gmail.com"
BATCH_SIZE = 100
FIELDS = "(UID X-GM-MSGID X-GM-THRID FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS (TO FROM SUBJECT)])"
INCOMPLETE = "Gmail returned incomplete message metadata. MentionBar will retry."


class FeedError(Exception):
    pass


def normalized(address):
    local, separator, domain = address.strip().lower().rpartition("@")
    if not separator:
        return ""
    local = local.partition("+")[0]
    if domain in ("gmail.com", "googlemail.com"):
        return local.replace(".", "") + "@gmail.com"
    return local + "@" + domain


def search(mail, *criteria):
    status, data = mail.uid("SEARCH", None, *criteria)
    if status != "OK" or not isinstance(data, list) or not data:
        raise FeedError("Gmail could not search the inbox. MentionBar will retry.")
    try:
        uids = b" ".join(data).split()
    except TypeError:
        raise FeedError(INCOMPLETE) from None
    if any(not re.fullmatch(rb"[1-9][0-9]*", uid) for uid in uids):
        raise FeedError(INCOMPLETE)
    return list(dict.fromkeys(uids))


def fetched_records(parts):
    metadata = None
    headers = None
    for part in parts:
        if isinstance(part, tuple):
            if metadata is not None or len(part) != 2 or not all(isinstance(item, bytes) for item in part):
                raise FeedError(INCOMPLETE)
            metadata, headers = part
        elif isinstance(part, bytes) and metadata is not None:
            metadata += b" " + part
            if part.rstrip().endswith(b")"):
                yield metadata, headers
                metadata = headers = None
        # imaplib can also expose unsolicited FLAGS updates, which carry no message headers.
    if metadata is not None:
        raise FeedError(INCOMPLETE)


def metadata_field(metadata, pattern):
    result = re.search(pattern, metadata, re.IGNORECASE)
    if result is None:
        raise FeedError(INCOMPLETE)
    return result.group(1)


def mention(metadata, header_bytes, address, since):
    flag_list = metadata_field(metadata, rb'\bFLAGS\s+\(([^)]*)\)').upper().split()
    if b"\\SEEN" in flag_list or b"\\DELETED" in flag_list:
        return None
    try:
        date = metadata_field(metadata, rb'\bINTERNALDATE\s+"([^"]+)"').decode("ascii")
        parsed = parsedate_to_datetime(date)
        if parsed.tzinfo is None:
            raise ValueError
        received = parsed.timestamp()
    except (UnicodeError, ValueError, OverflowError):
        raise FeedError(INCOMPLETE) from None
    if received < since:
        return None
    headers = BytesHeaderParser(policy=policy.default).parsebytes(header_bytes)
    own = normalized(address)

    def contains_user(name):
        return any(normalized(mailbox) == own for _, mailbox in getaddresses(headers.get_all(name, [])))

    if not contains_user("To") or contains_user("From"):
        return None
    message_id = int(metadata_field(metadata, rb"\bX-GM-MSGID\s+([0-9]+)\b"))
    thread_id = int(metadata_field(metadata, rb"\bX-GM-THRID\s+([0-9]+)\b"))
    return {"id": "gmail:{}:{:x}".format(address.lower(), message_id),
            "title": str(headers.get("Subject") or "(No subject)"),
            "detail": "Direct email · " + str(headers.get("From") or "Unknown sender"),
            "url": "https://mail.google.com/mail/u/?{}#inbox/{:x}".format(urlencode({"authuser": address}), thread_id),
            "date": received}


def fetch(mail, address, since):
    uids = search(mail, "UNSEEN", "X-GM-RAW", '"after:{}"'.format(max(0, math.floor(since) - 1)))
    matches = {}
    for start in range(0, len(uids), BATCH_SIZE):
        batch = uids[start:start + BATCH_SIZE]
        pending = set(batch)
        status, parts = mail.uid("FETCH", b",".join(batch), FIELDS)
        if status != "OK" or not isinstance(parts, list):
            raise FeedError("Gmail could not read message headers. MentionBar will retry.")
        for metadata, headers in fetched_records(parts):
            uid = metadata_field(metadata, rb"\bUID\s+([0-9]+)\b")
            if uid not in pending:
                raise FeedError(INCOMPLETE)
            pending.remove(uid)
            item = mention(metadata, headers, address, since)
            if item:
                matches[item["id"]] = item
        # A UID can vanish between SEARCH and FETCH when a message leaves the inbox.
        if pending and search(mail, "UID", b",".join(sorted(pending)), "UNSEEN"):
            raise FeedError(INCOMPLETE)
    return list(matches.values())


def all_mail_folder(mail):
    status, folders = mail.list()
    if status == "OK":
        for folder in folders:
            if not isinstance(folder, bytes):
                continue
            # Preserve the server's quoted mailbox name, including localized modified UTF-7.
            match = re.fullmatch(rb'\(([^)]*)\) (?:"(?:\\.|[^"])*"|NIL) (.+)', folder)
            if match and b"\\ALL" in match[1].upper().split() and not re.search(rb'[\r\n]', match[2]):
                return match[2]
    raise FeedError("Gmail’s All Mail folder is unavailable over IMAP. Check its visibility in Gmail settings.")


def activity_threads(mail, thread_ids):
    if not isinstance(thread_ids, list) or not 1 <= len(thread_ids) <= 100 or not all(
            isinstance(t, str) and re.fullmatch(r'[0-9a-f]{1,16}', t) for t in thread_ids):
        raise FeedError("Invalid Gmail reply check.")
    decimal_ids = [str(int(t, 16)) for t in dict.fromkeys(thread_ids)]
    result = {}
    fields = ("(UID X-GM-MSGID X-GM-THRID X-GM-LABELS FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS "
              "(MESSAGE-ID IN-REPLY-TO REFERENCES FROM TO CC BCC AUTO-SUBMITTED CONTENT-TYPE)])")
    for start in range(0, len(decimal_ids), 15):
        group = decimal_ids[start:start + 15]
        criteria = ["OR"] * (len(group) - 1)
        for thread_id in group:
            criteria.extend(["X-GM-THRID", thread_id])
        uids = search(mail, *criteria)
        if len(uids) > 5000:
            continue
        threads = {format(int(t), "x"): [] for t in group}
        complete = True
        for offset in range(0, len(uids), BATCH_SIZE):
            batch = uids[offset:offset + BATCH_SIZE]
            pending = set(batch)
            status, parts = mail.uid("FETCH", b",".join(batch), fields)
            if status != "OK" or not isinstance(parts, list):
                complete = False
                break
            for metadata, raw_headers in fetched_records(parts):
                uid = metadata_field(metadata, rb'\bUID\s+([0-9]+)\b')
                thread = format(int(metadata_field(metadata, rb'\bX-GM-THRID\s+([0-9]+)\b')), 'x')
                if uid not in pending or thread not in threads:
                    raise FeedError(INCOMPLETE)
                pending.remove(uid)
                message_id = int(metadata_field(metadata, rb'\bX-GM-MSGID\s+([0-9]+)\b'))
                raw_labels = metadata_field(metadata, rb'\bX-GM-LABELS\s+\(((?:[^()"\\]|"(?:\\.|[^"\\])*"|\\.)*)\)')
                labels = re.findall(rb'"(?:\\.|[^"\\])*"|[^\s()]+', raw_labels.upper())
                flags = metadata_field(metadata, rb'\bFLAGS\s+\(([^)]*)\)').upper().split()
                date = parsedate_to_datetime(metadata_field(metadata, rb'\bINTERNALDATE\s+"([^"]+)"').decode("ascii"))
                if date.tzinfo is None:
                    raise FeedError(INCOMPLETE)
                headers = BytesHeaderParser(policy=policy.default).parsebytes(raw_headers)
                threads[thread].append({"id": format(message_id, "x"), "timestamp": date.timestamp(),
                                        "sent": b"\\SENT" in labels,
                                        "draft": b"\\DRAFT" in flags or b"\\DRAFT" in labels or b"\\DRAFTS" in labels,
                                        "headers": [{"name": name, "value": str(value)} for name, value in headers.items()]})
            if pending:
                complete = False
                break
        if complete:
            result.update(threads)
    return result


def handle(request, connect=imaplib.IMAP4_SSL):
    if not isinstance(request, dict):
        raise FeedError("Invalid Gmail request.")
    mode = request.get("mode")
    address = request.get("address")
    password = request.get("password")
    if not isinstance(address, str) or not re.fullmatch(r"[A-Za-z0-9_.+%'-]+@[A-Za-z0-9.-]+", address):
        raise FeedError("Enter the full email address you use to sign in to Gmail.")
    if not isinstance(password, str) or not re.fullmatch(r"[A-Za-z0-9]{16}", password.replace(" ", "")):
        raise FeedError("Enter the 16-character app password generated by Google.")
    since = request.get("since")
    if mode not in ("verify", "fetch", "activities") or (mode == "fetch" and not isinstance(since, (float, int))):
        raise FeedError("Invalid Gmail check.")
    if mode == "fetch" and not math.isfinite(since):
        raise FeedError("Invalid Gmail check.")
    mail = connect(HOST, 993, ssl_context=ssl.create_default_context(), timeout=25)
    try:
        try:
            mail.login(address, password.replace(" ", ""))
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error:
            raise FeedError("Gmail rejected the sign-in. Check the address and Google app password, and confirm this account allows IMAP.") from None
        if mode == "activities":
            status, _ = mail.select(all_mail_folder(mail), readonly=True)
            if status != "OK":
                raise FeedError("Gmail could not examine All Mail for replies.")
            return {"threads": activity_threads(mail, request.get("threads"))}
        status, _ = mail.select("INBOX", readonly=True)
        if status != "OK":
            raise FeedError("Gmail could not open your inbox. Check whether IMAP access is enabled for this account.")
        return {"ok": True} if mode == "verify" else {"mentions": fetch(mail, address, since)}
    finally:
        with contextlib.suppress(OSError, imaplib.IMAP4.error):
            mail.logout()


def main():
    try:
        raw = sys.stdin.buffer.read(8193)
        if len(raw) > 8192:
            raise FeedError("Invalid Gmail request.")
        result = handle(json.loads(raw))
    except FeedError as error:
        result = {"error": str(error)}
    except (OSError, imaplib.IMAP4.error):
        result = {"error": "Could not reach Gmail over secure IMAP. Check your connection and whether this account allows IMAP."}
    except Exception:
        result = {"error": "Gmail could not complete this check. MentionBar will retry."}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
