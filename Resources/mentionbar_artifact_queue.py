"""Fill the private artifact cache for GitHub PRs currently saved in MentionBar."""
import fcntl
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mentionbar_artifacts as artifacts
from mentionbar_reviews import SUPPORT


def open_queue(folder):
    db_path = folder / "queue.sqlite3"
    os.close(os.open(db_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600))
    db = sqlite3.connect(db_path, timeout=5)
    db.execute("""CREATE TABLE IF NOT EXISTS retries(
        key TEXT PRIMARY KEY, revision TEXT NOT NULL, attempts INTEGER NOT NULL, after REAL NOT NULL)""")
    return db


def cooling_down(db, key, revision, now):
    return db.execute("SELECT 1 FROM retries WHERE key=? AND revision=? AND after>?",
                      (key, revision, now)).fetchone() is not None


def backoff(db, key, revision, now):
    row = db.execute("SELECT attempts FROM retries WHERE key=? AND revision=?", (key, revision)).fetchone()
    attempts = row[0] + 1 if row else 1
    delay = min(6 * 3600, 900 * 2 ** min(attempts - 1, 5))
    with db:
        db.execute("INSERT OR REPLACE INTO retries VALUES (?,?,?,?)", (key, revision, attempts, now + delay))


def completed(db, key):
    with db:
        db.execute("DELETE FROM retries WHERE key=?", (key,))


def fill(root, urls, db, service, now):
    summary = {"ok": True, "total": len(urls), "cached": 0, "generated": 0, "failed": 0,
               "deferred": 0, "unavailable": 0}
    if not urls:
        return summary
    if cooling_down(db, "github", "", now()):
        return {**summary, "deferred": len(urls)}
    try:
        revisions = service.resolve_revisions(urls, root=root)
    except service.ArtifactError as exc:
        backoff(db, "github", "", now())
        return {**summary, "failed": len(urls), "error": str(exc)}
    completed(db, "github")
    cached = {(a["url"].lower(), a["head"], a["base"]) for a in service.list_artifacts(root=root)["artifacts"] if a.get("formatVersion", 1) >= 2}
    for url in urls:
        if url not in revisions:
            summary["unavailable"] += 1
            continue
        head, base = revisions[url]["head"], revisions[url]["base"]
        revision = "v2:" + head + ":" + base
        if (url, head, base) in cached:
            summary["cached"] += 1
            completed(db, url)
            continue
        if cooling_down(db, url, revision, now()) or cooling_down(db, "claude", "", now()):
            summary["deferred"] += 1
            continue
        try:
            service.get_artifact(url, root=root, expected_revision=(head, base))
        except service.ClaudeUnavailable as exc:
            backoff(db, "claude", "", now())
            summary["failed"] += 1
            summary["error"] = str(exc)
        except service.ArtifactError as exc:
            backoff(db, url, revision, now())
            summary["failed"] += 1
            summary.setdefault("error", str(exc))
        else:
            completed(db, "claude")
            completed(db, url)
            summary["generated"] += 1
    return summary


def sync(root=SUPPORT, *, service=artifacts, now=time.time):
    root = Path(root)
    folder = artifacts.artifact_store(root, create=True)
    # Click-to-open and background work share the generator's per-PR revision lock.
    with os.fdopen(os.open(folder / "queue.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ok": True, "busy": True}
        with closing(open_queue(folder)) as db:
            return fill(root, artifacts.inbox_prs(root), db, service, now)


def main():
    if sys.argv[1:] != ["sync"]:
        print(json.dumps({"ok": False, "error": "Expected sync."}))
        return 1
    try:
        print(json.dumps(sync()))
        return 0
    except artifacts.ArtifactError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        print(json.dumps({"ok": False, "error": "MentionBar could not read its local artifact queue."}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
