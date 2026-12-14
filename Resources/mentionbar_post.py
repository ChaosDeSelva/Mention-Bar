"""Publish an explicitly confirmed COMMENT review against the exact PR snapshot the user saw."""
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import unicodedata
from contextlib import closing, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path

from mentionbar_reviews import LOGIN, PR_URL, SHA, SUPPORT, ReviewError, gh_executable


MAX_BODY = 8000


class PostError(Exception):
    pass


class GitHubRejection(PostError):
    pass


class PublicationPaused(PostError):
    pass


@dataclass(frozen=True)
class ReviewPost:
    request_id: str
    repository: str
    number: int
    url: str
    head: str
    base: str
    actor: str
    body: str
    draft: bool
    actor_id: str = ""
    pr_id: str = ""


def _run(binary, args, env, payload=None):
    error = "GitHub could not complete the request. Check your gh login and repository access."
    try:
        result = subprocess.run([binary, *args], input=payload, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=30, check=True,
                                env=env, encoding="utf-8")
        if "--include" in args:
            _, separator, body = result.stdout.replace("\r\n", "\n").partition("\n\n")
            if not separator:
                raise PostError("GitHub did not return the submission receipt.")
            return body
        return result.stdout
    except subprocess.CalledProcessError as failure:
        if "--include" in args:
            status = re.match(r"HTTP/[\d.]+ (400|401|403|404|405|410|415|422|429)\b", failure.stdout or "")
            if status:
                raise GitHubRejection(f"GitHub rejected the review (HTTP {status[1]}). Check the PR and your access before retrying.") from None
        raise PostError(error) from None
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise PostError(error) from None


class GitHub:
    def __init__(self, pin_token=False):
        try:
            self.binary = gh_executable()
        except ReviewError as error:
            raise PostError(str(error)) from None
        self.env = {**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"}
        if pin_token:
            # Keep verification and submission on one identity if another process switches the active gh account.
            token = _run(self.binary, ["auth", "token", "--hostname", "github.com"], self.env).strip()
            if not token or any(c.isspace() for c in token):
                raise PostError("GitHub could not identify the credential for this review.")
            self.env["GH_TOKEN"] = token

    def api(self, endpoint, data):
        headers = [] if endpoint == "graphql" else ["--include"]
        raw = _run(self.binary, ["api", "--hostname", "github.com", "--method", "POST", *headers, endpoint,
                                "--input", "-"], self.env, json.dumps(data))
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            raise PostError("GitHub returned an unreadable response.") from None


_QUERY = """query MentionBarPostCheck($owner:String!, $repo:String!, $number:Int!, $login:String!, $cursor:String) {
    viewer { id login }
    repository(owner:$owner, name:$repo) {
      nameWithOwner viewerPermission isArchived
      pullRequest(number:$number) {
        id url state isDraft baseRefOid headRefOid
        reviews(author:$login, last:40, before:$cursor) {
          nodes { url state body author { login } commit { oid } }
          pageInfo { hasPreviousPage startCursor }
        }
      }
    }
}"""


def _snapshot(post, github):
    owner, repo = post.repository.split("/")
    cursor, seen, match, pending = None, set(), None, False
    viewer_id, pr_id = post.actor_id, post.pr_id
    for _ in range(100):
        data = github.api("graphql", {"query": _QUERY, "variables": {
            "owner": owner, "repo": repo, "number": post.number, "login": post.actor, "cursor": cursor}})
        try:
            if data.get("errors"):
                raise PostError("GitHub could not verify your review permissions or complete review history.")
            viewer, repository = data["data"]["viewer"], data["data"]["repository"]
            pr = repository["pullRequest"]
            if (viewer["login"].lower() != post.actor.lower() or not viewer["id"]
                    or viewer_id and viewer["id"] != viewer_id):
                raise PostError("The active GitHub account changed. Reopen the draft as the intended reviewer.")
            if (repository["nameWithOwner"].lower() != post.repository.lower() or not pr["id"]
                    or pr["url"].lower() != post.url.lower() or pr_id and pr["id"] != pr_id):
                raise PostError("The GitHub pull request no longer matches the draft.")
            if repository["isArchived"] or repository["viewerPermission"] not in ("READ", "TRIAGE", "WRITE", "MAINTAIN", "ADMIN"):
                raise PostError("GitHub did not confirm access to an active repository for this review.")
            if (pr["state"] != "OPEN" or pr["isDraft"] is not post.draft or pr["headRefOid"] != post.head
                    or pr["baseRefOid"] != post.base):
                raise PostError("The PR closed, its draft status changed, or its commits changed. Review the current diff first.")
            viewer_id, pr_id = viewer["id"], pr["id"]
            history = pr["reviews"]
            for review in history["nodes"]:
                if review["author"]["login"].lower() != post.actor.lower():
                    raise PostError("GitHub returned an unexpected review author.")
                if review["state"] == "PENDING":
                    pending = True
                if (review["state"] == "COMMENTED" and review["body"] == post.body
                        and (review["commit"] or {}).get("oid") == post.head):
                    if not re.fullmatch(re.escape(post.url) + r"#pullrequestreview-[1-9][0-9]*", review["url"], re.I | re.ASCII):
                        raise PostError("GitHub did not identify the matching review.")
                    match = review["url"]
            page = history["pageInfo"]
            if page["hasPreviousPage"] is False:
                if pending and not match:
                    raise PostError("You already have a pending GitHub review on this PR. Resolve that draft before posting.")
                return viewer_id, pr_id, match
            cursor = page["startCursor"]
            if not cursor or cursor in seen:
                break
            seen.add(cursor)
        except (KeyError, TypeError, AttributeError, ValueError):
            raise PostError("GitHub returned incomplete review information.") from None
    raise PostError("GitHub could not verify the complete history for this draft.")


def validate_body(body):
    if (not isinstance(body, str) or not body.strip() or len(body) > MAX_BODY
            or any(c != "\n" and unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") for c in body)):
        raise PostError("Use a nonempty review of up to 8000 characters with no hidden control characters.")


def prepare_post(request_id, body, item, *, github=None):
    validate_body(body)
    if (not isinstance(item, dict) or not isinstance(request_id, str)
            or not re.fullmatch(r"[0-9a-f]{64}", request_id) or item.get("id") != request_id):
        raise PostError("This draft does not belong to the selected review request.")
    url = item.get("url", "")
    target = PR_URL.fullmatch(url) if isinstance(url, str) else None
    if (not target or target[2] in (".", "..") or target[1] + "/" + target[2] != item.get("repository")
            or type(item.get("number")) is not int or int(target[3]) != item["number"]
            or type(item.get("draft", False)) is not bool
            or not LOGIN.fullmatch(str(item.get("viewer") or ""))
            or any(not SHA.fullmatch(str(item.get(key, ""))) for key in ("head_sha", "base_sha"))):
        raise PostError("The saved review target could not be verified.")
    post = ReviewPost(request_id, item["repository"], item["number"], url, item["head_sha"],
                      item["base_sha"], item["viewer"], body, item.get("draft", False))
    viewer_id, pr_id, _ = _snapshot(post, github or GitHub())
    return replace(post, actor_id=viewer_id, pr_id=pr_id)


def _submit(post, github):
    data = github.api(f"/repos/{post.repository}/pulls/{post.number}/reviews",
                      {"commit_id": post.head, "event": "COMMENT", "body": post.body})
    try:
        review_id = data["id"]
        expected = post.url + "#pullrequestreview-" + str(review_id)
        if (type(review_id) is int and review_id > 0 and data["state"] == "COMMENTED"
                and data["user"]["node_id"] == post.actor_id and data["commit_id"] == post.head
                and data["body"] == post.body and data["html_url"].lower() == expected.lower()):
            return expected
    except (KeyError, TypeError, AttributeError):
        pass
    raise PostError("GitHub did not return a receipt matching the approved review.")


def find_existing_review(post, *, github=None):
    return _snapshot(post, github or GitHub(pin_token=True))[2]


def publish_approved(post, *, github=None, journal_path=None, write_guard=nullcontext):
    """Publish a frozen COMMENT after caller authorization and a final pinned GitHub recheck."""
    if not post.actor_id or not post.pr_id:
        raise PostError("Verify the draft before asking for approval.")
    github = github or GitHub(pin_token=True)
    _, _, existing = _snapshot(post, github)
    path = Path(journal_path) if journal_path is not None else SUPPORT / "review-posts.sqlite3"
    target = json.dumps([post.pr_id, post.actor_id, post.head])
    digest = hashlib.sha256(post.body.encode("utf-8")).hexdigest()
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        with closing(sqlite3.connect(path, timeout=10)) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("""CREATE TABLE IF NOT EXISTS posts (
                    request TEXT PRIMARY KEY, target TEXT NOT NULL, digest TEXT NOT NULL, url TEXT,
                    UNIQUE(target, digest))""")
                prior = db.execute("SELECT request,target,digest,url FROM posts WHERE request=? OR (target=? AND digest=?)",
                                   (post.request_id, target, digest)).fetchall()
                if any(row[1:3] != (target, digest) for row in prior):
                    raise PostError("A different review was already submitted or attempted for this request.")
                if existing:
                    db.execute("INSERT OR IGNORE INTO posts VALUES (?,?,?,?)", (post.request_id, target, digest, existing))
                    db.execute("UPDATE posts SET url=? WHERE target=? AND digest=?", (existing, target, digest))
                    return {"status": "already_posted", "url": existing}
                if prior and prior[0][3]:
                    return {"status": "already_posted", "url": prior[0][3]}
                if db.execute("SELECT 1 FROM posts WHERE target=? AND url IS NULL", (target,)).fetchone():
                    raise PostError("An earlier submission may have reached GitHub. Check the PR before attempting another review.")
                db.execute("INSERT INTO posts VALUES (?,?,?,NULL)", (post.request_id, target, digest))
            # The durable intent survives a crash between GitHub accepting the review and returning its receipt.
            try:
                with write_guard():
                    receipt = _submit(post, github)
            except (GitHubRejection, PublicationPaused):
                with db:
                    db.execute("DELETE FROM posts WHERE request=? AND url IS NULL", (post.request_id,))
                raise
            except PostError:
                try:
                    _, _, receipt = _snapshot(post, github)
                except PostError:
                    receipt = None
                if not receipt:
                    raise PostError("Submission could not be confirmed. Check GitHub; MentionBar will not repeat it.") from None
            with db:
                db.execute("UPDATE posts SET url=? WHERE request=?", (receipt, post.request_id))
            return {"status": "posted", "url": receipt}
    except (sqlite3.Error, OSError):
        raise PostError("MentionBar could not verify its local posting receipt. Check the PR before retrying.") from None
