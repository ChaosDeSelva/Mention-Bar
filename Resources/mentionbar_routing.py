"""Route new personal PR invitations to dedicated Claude conversations."""
import fcntl
import hashlib
import json
import math
import os
import re
import signal
import sqlite3
import subprocess
import time
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

import mentionbar_herdr as herdr
from mentionbar_herdr import NavigationError
from mentionbar_post import PostError, PublicationPaused, find_existing_review, prepare_post, publish_approved, validate_body
from mentionbar_reviews import ReviewError, candidates, verified_reviews


class GradingInterrupted(PublicationPaused):
    """The write guard stopped before making a GitHub request."""


def verify_graded_review(item, *, root, body=None, clean=False, refresh_evidence=False):
    try:
        from mentionbar_review_panel import PanelError, require_panel
    except ImportError:
        raise ReviewError("The local review panel is unavailable. Reinstall MentionBar to finish grading.") from None
    try:
        report = require_panel(item, root=root, clean=clean, refresh_evidence=refresh_evidence)
    except PanelError as exc:
        raise ReviewError(str(exc)) from None
    if body is not None and (not body or body != report.get("public_feedback")):
        raise ReviewError("Use the exact public_feedback from the completed graded review. "
                          "Its grades and coverage stay in Herdr.")
    return report


def _worker_is_open(rid, target):
    name, sid = target["session"], target["claude_session"]
    for agent in herdr.candidates(name, sid):
        if (agent.get("terminal_id") == target.get("terminal")
                or (agent.get("agent_session") or {}).get("value") == sid
                or "mb-" + rid[:28] in (agent.get("name"), agent.get("agent_name"))):
            if any(herdr.session_id(pid) == sid for pid in herdr.pane_processes(name, agent["pane_id"])):
                return True
    return False


class ReviewRouter:
    def __init__(self, queue, *, resolve=verified_reviews, launch=None, clock=time.time, is_open=_worker_is_open,
                 verify=verify_graded_review):
        self.queue, self.resolve, self.launch, self.clock, self.is_open = queue, resolve, launch, clock, is_open
        self.verify = verify

    def _db(self):
        db = self.queue._open()
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS routed_reviews (
                id TEXT PRIMARY KEY, invitation TEXT UNIQUE NOT NULL, epoch INTEGER NOT NULL,
                phase TEXT NOT NULL, body TEXT)""")
            db.execute("CREATE TABLE IF NOT EXISTS graded_requests (id TEXT PRIMARY KEY)")
        return db

    @contextmanager
    def _lock(self, name, mode):
        path = self.queue.state_path.with_name(name)
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), "r+") as lock:
            fcntl.flock(lock, mode)
            yield

    @staticmethod
    def _epoch(db):
        row = db.execute("SELECT value FROM settings WHERE key='routing_since'").fetchone()
        return row[0] if row else 0

    def status(self):
        with closing(self._db()) as db:
            epoch = self._epoch(db)
            row = db.execute("SELECT value FROM settings WHERE key='auto_post'").fetchone()
            return {"enabled": bool(epoch), "since": epoch or None, "autoPost": bool(row and row[0])}

    def configure_auto_post(self, enabled):
        with self._lock("review-routing-policy.lock", fcntl.LOCK_EX), closing(self._db()) as db, db:
            db.execute("INSERT OR REPLACE INTO settings VALUES ('auto_post',?)", (int(enabled),))
            if not enabled:
                db.execute("UPDATE routed_reviews SET phase='verify_held' WHERE phase='submitting'")
        return self.status()

    def configure(self, enabled):
        with self._lock("review-routing-policy.lock", fcntl.LOCK_EX), closing(self._db()) as db, db:
            previous = self._epoch(db)
            if bool(previous) != enabled:
                # GitHub dates events to whole seconds. Exclude the partially elapsed activation second.
                epoch = math.ceil(self.clock()) if enabled else 0
                db.execute("INSERT OR REPLACE INTO settings VALUES ('routing_since',?)", (epoch,))
        return self.status()

    def _eligible(self, epoch, target=None):
        alert_ids = {}
        inbox = candidates(self.queue.inbox_path, epoch, alert_ids=alert_ids)
        selected = {key: {reason: date for reason, date in reasons.items() if date >= epoch}
                    for key, reasons in inbox.items() if target is None or key == target}
        result = self.resolve({key: reasons for key, reasons in selected.items() if reasons},
                              epoch, fresh_invitations=True)
        for item in result:
            owner, repo = item["repository"].lower().split("/")
            item["alertID"] = alert_ids[(owner, repo, item["number"]), item["reason"]]
        return result

    def _admit(self, item, epoch):
        invitation = item["invitation"]
        rid = item["id"]
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if self._epoch(db) != epoch:
                return False
            existing = db.execute("SELECT acknowledged FROM events WHERE id=?", (rid,)).fetchone()
            if existing and existing[0]:
                return False
            db.execute("INSERT OR IGNORE INTO routed_reviews(id,invitation,epoch,phase) VALUES (?,?,?,'queued')",
                       (rid, invitation, epoch))
            row = db.execute("SELECT phase FROM routed_reviews WHERE id=? AND epoch=?", (rid, epoch)).fetchone()
            if not row or row[0] != "queued":
                return False
            db.execute("INSERT OR IGNORE INTO graded_requests VALUES (?)", (rid,))
            db.execute("INSERT OR IGNORE INTO events(id) VALUES (?)", (rid,))
            db.execute("""INSERT INTO event_targets VALUES (?,?) ON CONFLICT(id) DO UPDATE SET target=excluded.target
                WHERE json_extract(event_targets.target,'$.alertID') IS NULL""", (rid, json.dumps(item)))
            return True

    def _record(self, rid, state, *, destination=None, phase=None, body=None):
        with closing(self._db()) as db, db:
            if phase is not None:
                db.execute("UPDATE routed_reviews SET phase=?, body=? WHERE id=?", (phase, body, rid))
            db.execute("""INSERT INTO draft_decisions VALUES(?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET state=excluded.state,
                destination=COALESCE(excluded.destination,draft_decisions.destination), updated_at=excluded.updated_at
                WHERE draft_decisions.state NOT IN ('posted','no_findings') OR draft_decisions.state=excluded.state""",
                       (rid, state, json.dumps(destination) if destination else None, self.clock()))
            if state in ("posted", "no_findings"):
                db.execute("UPDATE events SET acknowledged=1 WHERE id=?", (rid,))

    def dispatched(self, rid, destination):
        with closing(self._db()) as db, db:
            first = db.execute("UPDATE routed_reviews SET phase='launched' WHERE id=? AND phase='queued'", (rid,)).rowcount
            db.execute("""INSERT INTO draft_decisions VALUES(?,'reviewing',?,?)
                ON CONFLICT(id) DO UPDATE SET destination=excluded.destination,
                state=CASE WHEN draft_decisions.state='error' AND ? THEN 'reviewing' ELSE draft_decisions.state END""",
                       (rid, json.dumps(destination), self.clock(), first))

    def dispatch(self):
        try:
            with self._lock("review-dispatch.lock", fcntl.LOCK_EX | fcntl.LOCK_NB):
                return self._dispatch_locked()
        except BlockingIOError:
            return {**self.status(), "busy": True}

    def _dispatch_locked(self):
        status = self.status()
        if not status["enabled"]:
            return status
        epoch, launched, failed = status["since"], 0, 0
        with closing(self._db()) as db:
            unfinished = db.execute("SELECT id,body FROM routed_reviews WHERE epoch=? AND phase IN ('submitting','verify_held')",
                                    (epoch,)).fetchall()
            workers = db.execute("""SELECT r.id,d.destination FROM routed_reviews r JOIN draft_decisions d USING(id)
                WHERE r.epoch=? AND r.phase='launched' AND d.state='reviewing' AND d.destination IS NOT NULL""",
                                 (epoch,)).fetchall()
        for rid, destination in workers:
            try:
                if not self.is_open(rid, json.loads(destination)):
                    self.failed(rid)
            except (NavigationError, ValueError, KeyError, OSError):
                pass
        for rid, body in unfinished:
            try:
                self.submit(rid, body)
            except (ReviewError, PostError):
                failed += 1
        for item in self._eligible(epoch):
            if not self._admit(item, epoch):
                continue
            try:
                launch = self.launch
                if launch is None:
                    from mentionbar_herdr_worker import ensure_worker
                    launch = ensure_worker
                destination = launch(item)
                self.dispatched(item["id"], destination)
                launched += 1
            except (NavigationError, OSError, ValueError):
                self._record(item["id"], "error")
                failed += 1
        return {**status, "launched": launched, "failed": failed}

    def job(self, rid):
        with closing(self._db()) as db:
            row = db.execute("""SELECT r.epoch, r.phase, r.body, t.target FROM routed_reviews r
                JOIN event_targets t USING(id) WHERE r.id=?""", (rid,)).fetchone()
            if not row or not self._epoch(db) or row[0] != self._epoch(db):
                raise ReviewError("Automatic reviews are disabled or this request belongs to an earlier activation.")
        return row[0], row[1], row[2], json.loads(row[3])

    def live(self, rid):
        epoch, _, _, saved = self.job(rid)
        owner, repo = saved["repository"].split("/")
        events = self._eligible(epoch, (owner, repo, saved["number"]))
        if not any(item["id"] == rid for item in events):
            raise ReviewError("The invitation, account, PR state or commit changed. This review has stopped.")
        return saved

    def failed(self, rid):
        self._record(rid, "error")

    def verify_evidence(self, item, **options):
        try:
            return self.verify(item, root=self.queue.state_path.parent, **options)
        except ReviewError:
            self.failed(item["id"])
            raise

    def _graded_request(self, rid):
        with closing(self._db()) as db:
            return db.execute("SELECT 1 FROM graded_requests WHERE id=?", (rid,)).fetchone() is not None

    def no_findings(self, rid):
        with self._lock("review-submit-"+rid+".lock", fcntl.LOCK_EX), self._lock("review-routing-policy.lock", fcntl.LOCK_SH):
            _, phase, _, _ = self.job(rid)
            if phase == "no_findings":
                return
            if phase not in ("queued", "launched"):
                raise ReviewError("This request already has a submission or a completed review.")
            try:
                item = self.live(rid)
                self.verify_evidence(item, clean=True, refresh_evidence=True)
            except ReviewError:
                self.failed(rid)
                raise
            self._record(rid, "no_findings", phase="no_findings")

    def _journal_receipt(self, rid, body, item, remote_url=None):
        path = self.queue.state_path.with_name("review-posts.sqlite3")
        if not path.exists():
            return False, None
        digest = hashlib.sha256(body.encode("utf8")).hexdigest()
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=5)) as db, db:
            row = db.execute("SELECT url FROM posts WHERE request=? AND digest=?", (rid, digest)).fetchone()
            if not row:
                return False, None
            url = remote_url or row[0]
            if url is not None and not re.fullmatch(re.escape(item["url"]) + r"#pullrequestreview-[1-9][0-9]*", url, re.I):
                raise PostError("The posting receipt does not match this PR.")
            if remote_url:
                db.execute("UPDATE posts SET url=? WHERE request=? AND digest=?", (remote_url, rid, digest))
            return True, url

    def submit(self, rid, body, *, prepare=prepare_post, publish=publish_approved, existing=find_existing_review):
        validate_body(body)
        with self._lock("review-submit-"+rid+".lock", fcntl.LOCK_EX):
            _, phase, saved_body, item = self.job(rid)
            if saved_body is not None and saved_body != body:
                raise ReviewError("A different review body is already associated with this request.")
            if phase == "held":
                return self._hold(rid, body)
            if phase == "manual_submitting":
                raise ReviewError("A manually confirmed submission needs verification. Check the existing review.")
            if phase in ("no_findings", "dismissed"):
                raise ReviewError("This review was already closed without publication.")
            try:
                if phase in ("submitting", "posted", "verify_held"):
                    # An accepted review may itself clear the invitation. Recover its receipt without a write.
                    journaled, match = self._journal_receipt(rid, body, item)
                    if not match:
                        frozen = prepare(rid, body, item)
                        match = existing(frozen)
                        if match:
                            self._journal_receipt(rid, body, item, remote_url=match)
                    if match:
                        self._record(rid, "posted", phase="posted", body=body)
                        return {"status": "already_posted", "url": match}
                    if phase == "posted":
                        raise PostError("This review already has a local receipt. Check its status in GitHub.")
                    if phase == "verify_held" and journaled:
                        raise PostError("An earlier submission has no confirmed receipt. Check GitHub before retrying.")
                self.live(rid)
                self.verify_evidence(item, body=body)
                with closing(self._db()) as db, db:
                    db.execute("INSERT OR IGNORE INTO graded_requests VALUES (?)", (rid,))
                if phase == "verify_held" or not self.status()["autoPost"]:
                    return self._hold(rid, body)
                frozen = prepare(rid, body, item)
                with self._lock("review-routing-policy.lock", fcntl.LOCK_SH):
                    _, current, _, _ = self.job(rid)
                    if current == "verify_held" or not self.status()["autoPost"]:
                        return self._hold(rid, body)
                    self._record(rid, "reviewing", phase="submitting", body=body)
                try:
                    return self._publish(rid, frozen, body, publish)
                except GradingInterrupted as exc:
                    raise ReviewError(str(exc)) from None
                except PublicationPaused:
                    self.job(rid)
                    return self._hold(rid, body)
            except (ReviewError, PostError):
                self._record(rid, "error")
                raise

    def _hold(self, rid, body):
        self._record(rid, "ready", phase="held", body=body)
        return {"status": "draft_ready", "posted": False,
                "message": "Draft saved. Ask whether to post it and wait for the person to respond."}

    def dismiss_held(self, rid):
        with self._lock("review-submit-"+rid+".lock", fcntl.LOCK_EX):
            _, phase, _, _ = self.job(rid)
            if phase == "dismissed":
                return
            if phase != "held":
                raise ReviewError("Only a held draft can be discarded.")
            self._record(rid, "dismissed", phase="dismissed")

    def _publish(self, rid, frozen, body, publish, *, manual=False):
        @contextmanager
        def write_guard():
            if not manual or self._graded_request(rid):
                try:
                    self.verify_evidence(self.live(rid), body=body, refresh_evidence=True)
                except ReviewError as exc:
                    raise GradingInterrupted(str(exc)) from None
            with self._lock("review-routing-policy.lock", fcntl.LOCK_SH):
                try:
                    _, phase, _, _ = self.job(rid)
                except ReviewError as exc:
                    raise PublicationPaused(str(exc)) from None
                if not manual and (phase != "submitting" or not self.status()["autoPost"]):
                    raise PublicationPaused("Auto-post was switched off.")
                yield
        if publish is publish_approved:
            receipt = publish(frozen, write_guard=write_guard)
        else:
            with write_guard():
                receipt = publish(frozen)
        if receipt.get("status") not in ("posted", "already_posted") or not receipt.get("url"):
            raise PostError("GitHub did not confirm this review.")
        self._record(rid, "posted", phase="posted", body=body)
        return receipt

    def prepare_held(self, rid, *, prepare=prepare_post):
        _, phase, body, _ = self.job(rid)
        if phase not in ("held", "manual_submitting"):
            raise ReviewError("This request has no held draft to publish.")
        item = self.live(rid)
        if self._graded_request(rid):
            self.verify_evidence(item, body=body, refresh_evidence=True)
        return prepare(rid, body, item)

    def publish_held(self, rid, frozen, *, publish=publish_approved):
        with self._lock("review-submit-"+rid+".lock", fcntl.LOCK_EX):
            _, phase, body, item = self.job(rid)
            if (phase not in ("held", "manual_submitting") or frozen.request_id != rid
                    or frozen.body != body or frozen.url != item["url"] or frozen.head != item["head_sha"]
                    or frozen.base != item["base_sha"] or frozen.actor.lower() != item["viewer"].lower()):
                raise ReviewError("The confirmed review does not match the saved draft.")
            self.live(rid)
            try:
                self._record(rid, "reviewing", phase="manual_submitting", body=body)
                return self._publish(rid, frozen, body, publish, manual=True)
            except PostError:
                self.failed(rid)
                raise


def retire_old_channel(router):
    status = router.status()
    if not status["enabled"]:
        raise ReviewError("Enable dedicated review tabs before retiring a shared channel.")
    mcp = Path.home() / "Applications/MentionBar.app/Contents/Resources/mentionbar_mcp.py"
    if Path(__file__).resolve().with_name("mentionbar_mcp.py") != mcp:
        raise ReviewError("Run the shared-channel handoff from the installed MentionBar app.")
    return _retire_owner(router.queue.state_path.with_name("claude-review-listener.lock"), mcp)


def _retire_owner(lock, script):
    from mentionbar_herdr import capture_for_pid
    env = {**os.environ, "LC_ALL": "C", "TZ": "UTC"}

    def inspect(args):
        return subprocess.check_output(args, env=env, text=True, stderr=subprocess.DEVNULL,
                                       stdin=subprocess.DEVNULL, timeout=5).strip()

    if not lock.exists():
        return {"retired": False, "active": False}
    with lock.open("rb") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return {"retired": False, "active": False}
        except BlockingIOError:
            pass
        try:
            owners = inspect(["/usr/sbin/lsof", "-nP", "-t", str(lock)]).splitlines()
            for pid in owners:
                if not pid.isdigit() or int(pid) in (os.getpid(), os.getppid()) or int(pid) <= 1:
                    continue
                args = ["/bin/ps", "-ww", "-p", pid, "-o", "ppid=,command="]
                record = inspect(args)
                parent, command = record.split(None, 1)
                suffix = " -I " + str(script) + " --channel"
                if (not command.endswith(suffix) or
                        Path(command[:-len(suffix)]).name not in ("Python", "python3")):
                    continue
                started = inspect(["/bin/ps", "-p", pid, "-o", "lstart="])
                at = datetime.strptime(started, "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
                if not parent.isdigit() or not capture_for_pid(int(parent)):
                    continue
                if at.timestamp() >= script.stat().st_mtime:
                    return {"retired": False, "active": True, "current": True}
                if inspect(args) != record or inspect(["/bin/ps", "-p", pid, "-o", "lstart="]) != started:
                    continue
                os.kill(int(pid), signal.SIGTERM)
                return {"retired": True, "active": False}
        except (subprocess.CalledProcessError, ProcessLookupError):
            # The old stdio transport can already have disconnected during the handoff.
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return {"retired": False, "active": False}
            except BlockingIOError:
                pass
        except (ValueError, subprocess.TimeoutExpired):
            pass
    raise ReviewError("Could not verify the old shared channel's process. Its Claude session is still open.")
