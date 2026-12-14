"""Look up metadata for GitHub and Linear links in incoming direct messages."""

import json
import re
import signal
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from claude_feed import Connector, FeedError, LinearKeyClient
from mentionbar_reviews import ReviewError, gh_read

MAX_LINKS = 32
COMPONENT = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,240}"
NUMBER = r"[1-9][0-9]{0,8}"
ISSUE = r"[A-Za-z][A-Za-z0-9_]{0,32}-[1-9][0-9]{0,9}"
UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
UNKNOWN = {"title": None, "status": None, "unavailable": True}


def identity(url):
    if not isinstance(url, str) or len(url) > 1024 or not url.isascii() or any(c.isspace() for c in url):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme != "https":
        return None
    if parsed.netloc.lower() == "github.com":
        match = re.fullmatch(f"/({COMPONENT})/({COMPONENT})/(pull|issues)/({NUMBER})/?", parsed.path)
        if match:
            return ("github", match[1].lower(), match[2].lower(), match[3], match[4])
    elif parsed.netloc.lower() == "linear.app":
        match = re.fullmatch(f"/({COMPONENT})/issue/({ISSUE})(?:/{COMPONENT})?/?", parsed.path)
        if match:
            return ("linear", match[1].lower(), "issue", match[2].upper())
        match = re.fullmatch(
            f"/({COMPONENT})/(?:project/{COMPONENT}/)?(document|review)/({COMPONENT})/?", parsed.path
        )
        if match:
            slug = match[3]
            # Linear document and review URLs end with a stable ID, even if their titles are edited.
            suffix = re.search(r"(?:^|-)(" + UUID + r"|[A-Za-z0-9]{8,32})$", slug)
            if suffix:
                return ("linear", match[1].lower(), match[2], suffix[1].lower())
    return None


def clean(text, limit):
    if isinstance(text, str):
        value = " ".join("".join(c if c.isprintable() else " " for c in text).split())
        return value[:limit] or None
    return None


def metadata(item, state):
    title = clean(item.get("title"), 300)
    if title is None:
        return UNKNOWN
    return {"title": title, "status": clean(state, 70), "unavailable": False}


def github(urls, found, read=gh_read):
    fields = []
    for index, (_, key) in enumerate(urls):
        _, owner, repo, kind, number = key
        lookup = "pullRequest" if kind == "pull" else "issue"
        extra = " isDraft" if kind == "pull" else ""
        fields.append(
            f'r{index}:repository(owner:"{owner}",name:"{repo}")'
            "{node:" + f"{lookup}(number:{number})" + "{title url state" + extra + "}}"
        )
    results = read(
        ["graphql", "-f", "query=query MentionBarDMLinks {" + " ".join(fields) + "}"], partial_graphql=True
    )["data"]
    for index, (url, key) in enumerate(urls):
        repo = results.get("r" + str(index))
        item = repo.get("node") if isinstance(repo, dict) else None
        if isinstance(item, dict) and identity(item.get("url")) == key:
            state = item.get("state")
            if state in ("OPEN", "CLOSED", "MERGED"):
                state = "Draft" if state == "OPEN" and item.get("isDraft") else state.capitalize()
                found[url] = metadata(item, state)


@contextmanager
def linear_session(token):
    if token:
        client = LinearKeyClient(token)
        client.connect()
        yield client
    else:
        with tempfile.TemporaryDirectory(prefix="mentionbar-dm-links-") as directory:
            client = Connector(directory, "linear", link_lookup=True)
            try:
                client.connect()
                yield client
            finally:
                client.close()


def linear(url, key, client):
    kind, slug = key[-2:]
    if kind == "review":
        item = client.call("get_diff", {"urlOrId": url})
        response_url = item.get("appUrl")
    else:
        tool = "get_issue" if kind == "issue" else "get_document"
        args = {"id": slug}
        if kind == "issue":
            args["fields"] = ["id", "title", "url", "status"]
        item = client.call(tool, args)
        response_url = item.get("url")
    if identity(response_url) != key:
        return UNKNOWN
    status = item.get("status")
    if isinstance(status, dict):
        status = status.get("name")
    if kind == "review" and isinstance(status, str):
        status = status.replace("_", " ").capitalize()
    return metadata(item, status)


class LookupDeadline(Exception):
    pass


def expired(signum, frame):
    raise LookupDeadline()


def resolve(urls, token=None, *, read=gh_read, session=linear_session):
    found, groups = {}, {"github": [], "linear": []}
    for url in urls:
        if not isinstance(url, str) or url in found:
            continue
        key = identity(url)
        if key and len(found) < MAX_LINKS:
            found[url] = UNKNOWN
            groups[key[0]].append((url, key))
    if groups["github"]:
        try:
            signal.alarm(20)
            github(groups["github"], found, read)
        except (LookupDeadline, ReviewError, OSError, ValueError, TypeError, KeyError):
            pass
        finally:
            signal.alarm(0)
    if groups["linear"]:
        try:
            signal.alarm(38)
            with session(token) as client:
                for url, key in groups["linear"]:
                    try:
                        found[url] = linear(url, key, client)
                    except (FeedError, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
                        continue
        except (LookupDeadline, FeedError, OSError, ValueError, KeyError):
            pass
        finally:
            signal.alarm(0)
    return found


def main():
    signal.signal(signal.SIGALRM, expired)
    try:
        data = json.loads(sys.stdin.buffer.read(65537))
        urls, token = data["urls"], data.get("linearToken")
        if (
            not isinstance(urls, list)
            or len(urls) > MAX_LINKS
            or (token is not None and not isinstance(token, str))
        ):
            return 1
        print(json.dumps(resolve(urls, token), allow_nan=False))
        return 0
    except (OSError, ValueError, KeyError, TypeError):
        return 1


if __name__ == "__main__":
    sys.exit(main())
