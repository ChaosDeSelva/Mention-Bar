"""Local review queue shared by the MentionBar MCP tools and Claude channel."""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


SUPPORT = Path.home() / "Library/Application Support/MentionBar"
PR_URL = re.compile(r"https://github\.com/([A-Za-z0-9][A-Za-z0-9_-]*)/([A-Za-z0-9_.-]+)/pull/([1-9][0-9]{0,9})")
ALERT_ID = re.compile(r"github:[0-9]+:(review_requested|mention):([0-9]+)")
SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")


class ReviewError(Exception):
    pass


def candidates(inbox_path, started, *, alert_ids=None):
    try:
        with inbox_path.open(encoding="utf-8") as stream:
            rows = json.load(stream)["rows"]
        if not isinstance(rows, list):
            raise ValueError()
    except FileNotFoundError:
        return {}
    except (KeyError, ValueError, OSError, TypeError):
        raise ReviewError("MentionBar's saved inbox could not be read.") from None
    grouped = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("source") != "github":
            continue
        aid = ALERT_ID.fullmatch(str(row.get("id", "")))
        url = PR_URL.fullmatch(str(row.get("url", "")))
        if not aid or not url or url[2] in (".", ".."):
            continue
        reason, timestamp = aid[1], int(aid[2])
        if reason == "mention" and timestamp < started:
            continue
        activity = row.get("activity") or {}
        if isinstance(activity, dict) and activity.get("context") == "Merged" and activity.get("isComplete") is True:
            continue
        target = (url[1].lower(), url[2].lower(), int(url[3]))
        events = grouped.setdefault(target, {})
        if timestamp >= events.get(reason, 0):
            events[reason] = timestamp
            if alert_ids is not None:
                alert_ids[target, reason] = aid[0]
    return grouped


def gh_executable():
    paths = (Path.home() / ".local/bin/gh", Path("/opt/homebrew/bin/gh"),
             Path("/usr/local/bin/gh"), Path.home() / ".homebrew/bin/gh")
    binary = next((str(path) for path in paths if path.is_file() and os.access(path, os.X_OK)), None)
    if not binary:
        binary = shutil.which("gh")
    if not binary:
        raise ReviewError("Install GitHub CLI and sign in to github.com to verify review requests.")
    return binary


def gh_read(arguments, *, partial_graphql=False):
    binary = gh_executable()
    try:
        result = subprocess.run([binary, "api", "--hostname", "github.com", *arguments],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"},
                                encoding="utf-8", timeout=40, check=False)
        if result.returncode and not partial_graphql:
            raise ValueError()
        if partial_graphql:
            payload = json.loads(result.stdout)
            if not isinstance(payload.get("data"), dict):
                raise ValueError()
            return payload
        return [json.loads(line) for line in result.stdout.splitlines() if line]
    except (OSError, subprocess.TimeoutExpired, UnicodeError, ValueError, AttributeError):
        raise ReviewError("GitHub could not verify review activity. Check gh auth status and retry.") from None


def _timestamp(value):
    if not value:
        return 0
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _mention_trigger(viewer, target, pr, started, read):
    # A notification's reason can stay 'mention' after unrelated activity. Bind delivery to a real tagged post.
    owner, repo, number = target
    base = f"/repos/{owner}/{repo}"
    since = datetime.fromtimestamp(started, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    tag = re.compile(r"(?<![\w@])@" + re.escape(viewer) + r"(?![\w-])", re.IGNORECASE)
    latest_tag, last_response = (0, ""), 0

    def check(post, kind):
        nonlocal latest_tag, last_response
        user = ((post.get("user") or {}).get("login") or "").lower()
        if not user or post.get("state") == "PENDING":
            return
        created = _timestamp(post.get("submitted_at") or post.get("created_at"))
        edited = _timestamp(post.get("updated_at"))
        if user == viewer.lower():
            last_response = max(last_response, created)
        elif max(created, edited) >= started and tag.search(post.get("body") or ""):
            latest_tag = max(latest_tag, (max(created, edited), f"{kind}:{post['id']}"))

    check({"id": pr["id"], "body": pr.get("body"), "user": pr.get("author"),
           "created_at": pr.get("createdAt"), "updated_at": pr.get("lastEditedAt")}, "description")
    for kind, endpoint in (
        ("comment", f"{base}/issues/{number}/comments?per_page=100&since={since}"),
        ("inline", f"{base}/pulls/{number}/comments?per_page=100&since={since}"),
        ("review", f"{base}/pulls/{number}/reviews?per_page=100"),
    ):
        pages = read(["--method", "GET", "--paginate", endpoint, "--jq",
                      "[.[] | {id,user:{login:.user.login},body,state,submitted_at,created_at,updated_at}] | @json"])
        for page in pages:
            for post in page:
                check(post, kind)
    return latest_tag[1] if latest_tag[0] > last_response else None


def _request_id(pr, viewer):
    requests = pr["reviewRequests"]
    for request in requests["nodes"]:
        actor = (request or {}).get("requestedReviewer") or {}
        if (actor.get("login") or "").lower() == viewer.lower() and request.get("id"):
            return request["id"]
    if requests["pageInfo"]["hasNextPage"]:
        raise ReviewError("GitHub returned an incomplete reviewer list. Retry the review check.")
    return None


def verified_reviews(targets, started, read=gh_read, *, fresh_invitations=False):
    result = []
    incomplete = False
    ordered = sorted(targets, key=lambda target: max(targets[target].values()), reverse=True)
    for start in range(0, len(ordered), 20):
        batch = ordered[start:start + 20]
        selections = []
        for index, (owner, repo, number) in enumerate(batch):
            details = "body createdAt lastEditedAt" if "mention" in targets[batch[index]] else ""
            if fresh_invitations:
                details += (" timelineItems(last:100,itemTypes:[REVIEW_REQUESTED_EVENT]) { nodes {"
                            " ... on ReviewRequestedEvent { createdAt requestedReviewer { ... on User { login } } } } }")
            selections.append(f'r{index}: repository(owner:"{owner}", name:"{repo}") {{ '
                              f'pr: pullRequest(number:{number}) {{ id state isDraft author {{ login }} '
                              f'baseRefOid headRefOid {details} reviewRequests(first:100) {{ '
                              'nodes { id requestedReviewer { ... on User { login } } } pageInfo { hasNextPage } } } }')
        query = "query MentionBarListener { viewer { login } " + " ".join(selections) + " }"
        response = read(["graphql", "-f", "query=" + query], partial_graphql=True)
        data = response["data"]
        viewer = (data.get("viewer") or {}).get("login", "")
        if not LOGIN.fullmatch(viewer):
            raise ReviewError("GitHub could not identify the account for this review queue.")
        blocked = set()
        for error in response.get("errors") or []:
            path = error.get("path") or []
            if not path or path[0] == "viewer":
                raise ReviewError("GitHub returned incomplete review data. Retry the review check.")
            blocked.add(path[0])
            incomplete |= error.get("type") != "NOT_FOUND"
        for index, target in enumerate(batch):
            if f"r{index}" in blocked:
                continue
            pr = (data.get(f"r{index}") or {}).get("pr")
            if not pr or pr["state"] != "OPEN":
                continue
            if fresh_invitations and ((pr.get("author") or {}).get("login") or "").lower() == viewer.lower():
                continue
            head, base = pr["headRefOid"], pr["baseRefOid"]
            if not SHA.fullmatch(head or "") or not SHA.fullmatch(base or ""):
                raise ReviewError("GitHub did not return a valid commit for the requested review.")
            try:
                trigger, reason = _request_id(pr, viewer), "review_requested"
                if trigger and fresh_invitations:
                    times = [_timestamp(node["createdAt"]) for node in pr["timelineItems"]["nodes"] if node
                             and ((node.get("requestedReviewer") or {}).get("login") or "").lower() == viewer.lower()]
                    if "review_requested" not in targets[target] or not times or max(times) < started:
                        trigger = None
                if not trigger and "mention" in targets[target]:
                    trigger, reason = _mention_trigger(viewer, target, pr, started, read), "mention"
            except ReviewError:
                incomplete = True
                continue
            if not trigger:
                continue
            owner, repo, number = target
            repository = owner + "/" + repo
            identity = [viewer.lower(), pr["id"], reason, trigger, base, head, pr["isDraft"]]
            event_id = hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()
            result.append({"id": event_id, "repository": repository, "number": number,
                           "url": f"https://github.com/{repository}/pull/{number}", "base_sha": base,
                           "head_sha": head, "viewer": viewer, "reason": reason, "draft": pr["isDraft"]})
            if fresh_invitations:
                result[-1]["invitation"] = hashlib.sha256(json.dumps(identity[:4]).encode("utf-8")).hexdigest()
    if not result and incomplete:
        raise ReviewError("GitHub returned incomplete review data. Retry the review check.")
    return result


class ReviewQueue:
    def __init__(self, inbox_path=None, state_path=None, *, resolve=verified_reviews):
        self.inbox_path = Path(inbox_path) if inbox_path is not None else SUPPORT / "inbox.json"
        self.state_path = Path(state_path) if state_path is not None else SUPPORT / "review-listener.sqlite3"
        self.resolve = resolve
        self._cache_key, self._cache_time, self._events = None, 0, []
        self._lock = threading.RLock()

    def _open(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.close(os.open(self.state_path, os.O_CREAT | os.O_RDWR, 0o600))
        db = sqlite3.connect(self.state_path, timeout=10)
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value INTEGER NOT NULL)")
            db.execute("INSERT OR IGNORE INTO settings VALUES ('started', ?)", (int(time.time()),))
            db.execute("CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, acknowledged INTEGER NOT NULL DEFAULT 0)")
            db.execute("CREATE TABLE IF NOT EXISTS event_targets (id TEXT PRIMARY KEY, target TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS draft_decisions (
                id TEXT PRIMARY KEY, state TEXT NOT NULL, destination TEXT, updated_at REAL NOT NULL)""")
        return db

    def pending(self):
        try:
            with self._lock, closing(self._open()) as db:
                started = db.execute("SELECT value FROM settings WHERE key='started'").fetchone()[0]
                targets = candidates(self.inbox_path, started)
                if targets != self._cache_key or time.monotonic() - self._cache_time >= 900:
                    events = self.resolve(targets, started)
                    with db:
                        db.executemany("INSERT OR IGNORE INTO events(id) VALUES (?)", ((e["id"],) for e in events))
                        db.executemany("INSERT OR IGNORE INTO event_targets VALUES (?, ?)",
                                       ((e["id"], json.dumps(e)) for e in events))
                        self._supersede_old_drafts(db)
                    self._cache_key, self._cache_time, self._events = targets, time.monotonic(), events
                pending = []
                for event in self._events:
                    row = self._saved_target(db, event["id"], False)
                    if row:
                        pending.append(row)
                return pending
        except (KeyError, TypeError, ValueError, sqlite3.Error, OSError):
            raise ReviewError("MentionBar could not load or verify the local review queue.") from None

    def lookup(self, event_id):
        with self._lock:
            pinned = next((e for e in self.pending() if e["id"] == event_id), None)
            if not pinned:
                return None
            owner, repo = pinned["repository"].split("/")
            target = (owner, repo, pinned["number"])
            try:
                with closing(self._open()) as db:
                    started = db.execute("SELECT value FROM settings WHERE key='started'").fetchone()[0]
                targets = candidates(self.inbox_path, started)
                live = self.resolve({target: targets[target]}, started) if target in targets else []
            except (KeyError, TypeError, ValueError, OSError, sqlite3.Error):
                raise ReviewError("MentionBar could not recheck this review request.") from None
            if any(event["id"] == event_id for event in live):
                return pinned
            self._cache_key = None
            return None

    @staticmethod
    def _saved_target(db, event_id, acknowledged):
        row = db.execute("SELECT target FROM events JOIN event_targets USING(id) WHERE id=? AND acknowledged=?",
                         (event_id, acknowledged)).fetchone()
        return json.loads(row[0]) if row else None

    def presented(self, event_id):
        try:
            with self._lock, closing(self._open()) as db:
                return self._saved_target(db, event_id, True)
        except (OSError, ValueError, sqlite3.Error):
            raise ReviewError("MentionBar could not load the previously presented review.") from None

    @staticmethod
    def _supersede_old_drafts(db):
        db.execute("""UPDATE draft_decisions SET state='superseded', updated_at=?
            WHERE state='ready' AND EXISTS (
                SELECT 1 FROM event_targets old JOIN event_targets newer ON newer.rowid > old.rowid
                WHERE old.id=draft_decisions.id AND json_extract(old.target,'$.url') =
                    json_extract(newer.target,'$.url') COLLATE NOCASE
                AND json_extract(old.target,'$.viewer') = json_extract(newer.target,'$.viewer') COLLATE NOCASE)""",
                   (time.time(),))

    def acknowledge(self, event_id, outcome=None, destination=None):
        if outcome not in (None, "ready", "no_findings"):
            raise ReviewError("Unknown draft outcome.")
        try:
            with self._lock, closing(self._open()) as db, db:
                if not db.execute("UPDATE events SET acknowledged=1 WHERE id=?", (event_id,)).rowcount:
                    return False
                if outcome:
                    # A delayed or repeated acknowledgement must not revive a posted or dismissed draft.
                    db.execute("""INSERT INTO draft_decisions (id,state,destination,updated_at) VALUES (?,?,?,?)
                        ON CONFLICT(id) DO UPDATE SET state=excluded.state,
                        destination=COALESCE(draft_decisions.destination,excluded.destination),
                        updated_at=excluded.updated_at WHERE draft_decisions.state='ready'""",
                               (event_id, outcome, json.dumps(destination) if destination else None, time.time()))
                    if outcome == "ready":
                        self._supersede_old_drafts(db)
                return True
        except (OSError, sqlite3.Error):
            raise ReviewError("MentionBar could not save the review acknowledgement.") from None

    def resolve_draft(self, event_id, state):
        if state not in ("dismissed", "posted"):
            raise ReviewError("Unknown draft decision.")
        try:
            with self._lock, closing(self._open()) as db, db:
                if not self._saved_target(db, event_id, True):
                    return False
                db.execute("""INSERT INTO draft_decisions (id,state,updated_at) VALUES (?,?,?)
                    ON CONFLICT(id) DO UPDATE SET state=excluded.state, updated_at=excluded.updated_at
                    WHERE draft_decisions.state!='posted'""", (event_id, state, time.time()))
                return True
        except (OSError, ValueError, sqlite3.Error):
            raise ReviewError("MentionBar could not save the draft decision.") from None
