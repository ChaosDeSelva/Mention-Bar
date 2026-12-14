"""Read local review activity and reveal the Claude conversation for one request."""
import json
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mentionbar_herdr
import mentionbar_legacy_drafts
from mentionbar_reviews import ALERT_ID, LOGIN, PR_URL, SHA, SUPPORT


REQUEST_ID = re.compile(r"[0-9a-f]{64}")
ROUTE_FIELDS = ("session", "workspace", "tab", "pane", "terminal", "claude_session")


def _read_only(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)


def _requests(path):
    if not path.is_file():
        return []
    with closing(_read_only(path)) as db:
        db.execute("BEGIN")
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"event_targets", "events"}.issubset(tables):
            return []
        decision = "d.state,d.destination" if "draft_decisions" in tables else "NULL,NULL"
        join = "LEFT JOIN draft_decisions d ON d.id=t.id" if "draft_decisions" in tables else ""
        rows = db.execute(f"""SELECT t.id,t.target,e.acknowledged,{decision}
            FROM event_targets t JOIN events e ON e.id=t.id {join} ORDER BY t.rowid DESC""")
        seen, result = set(), []
        for rid, payload, acknowledged, state, raw_route in rows:
            try:
                target = json.loads(payload)
                match = PR_URL.fullmatch(target["url"])
                viewer = target["viewer"]
                if not match or match[2] in (".", "..") or not LOGIN.fullmatch(viewer):
                    continue
                key = (target["url"].lower(), viewer.lower())
                latest = key not in seen
                seen.add(key)
                alert = target.get("alertID")
                if not isinstance(alert, str) or not ALERT_ID.fullmatch(alert):
                    alert = None
                if not latest and not alert:
                    continue
                if (rid != target["id"] or not REQUEST_ID.fullmatch(rid)
                        or type(target["number"]) is not int or int(match[3]) != target["number"]
                        or not SHA.fullmatch(target["head_sha"]) or not SHA.fullmatch(target["base_sha"])
                        or type(target.get("draft", False)) is not bool):
                    continue
            except (ValueError, TypeError, KeyError):
                continue
            try:
                route = json.loads(raw_route) if raw_route else None
            except (ValueError, TypeError):
                route = None
            result.append((target, bool(acknowledged), state, route, latest, alert))
    return result


def _receipts(path):
    if not path.is_file():
        return {}
    with closing(_read_only(path)) as db:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='posts'").fetchone():
            return {}
        return dict(db.execute("SELECT request,url FROM posts"))


def _records(root):
    queue, posts = root / "review-listener.sqlite3", root / "review-posts.sqlite3"
    watch = [root, queue, posts, *(Path(str(path) + "-wal") for path in (queue, posts))]
    rows = _requests(queue)
    receipts = _receipts(posts)
    legacy = [t for t, acked, state, _, latest, _ in rows
              if latest and acked and not state and t["id"] not in receipts]
    offers = {}
    if legacy:
        source = mentionbar_legacy_drafts.live_source()
        if source:
            watch.append(source[0])
            offers = mentionbar_legacy_drafts.legacy_decisions(legacy, source=source)
    records = {}
    for target, acknowledged, state, route, latest, alert in rows:
        rid = target["id"]
        if rid in receipts:
            receipt = receipts[rid]
            if isinstance(receipt, str) and re.fullmatch(
                    re.escape(target["url"]) + r"#pullrequestreview-[1-9][0-9]*", receipt, re.I):
                state = "posted"
            elif state not in ("reviewing", "error", "failed"):
                # A durable intent can precede or outlive the GitHub response.
                continue
        elif state is None and acknowledged and rid in offers:
            state, route = "ready", offers[rid].get("destination")
        if state == "error":
            state = "failed"
        if state not in ("ready", "posted", "reviewing", "no_findings", "failed"):
            continue
        if not latest and state in ("ready", "reviewing"):
            continue
        if not isinstance(route, dict) or not all(isinstance(route.get(k), str) and route[k] for k in ROUTE_FIELDS):
            route = None
        public = {"id": rid, "url": target["url"], "viewer": target["viewer"], "head": target["head_sha"],
                  "base": target["base_sha"], "isDraft": target.get("draft", False),
                  "inHerdr": route is not None, "state": state, "isLatest": latest}
        if alert:
            public["alertID"] = alert
        records[rid] = (public, {**route, "number": target["number"]} if route else None)
    return records, [str(path) for path in watch if path.exists()]


def snapshot(root=SUPPORT):
    records, watch = _records(root)
    settings = {}
    queue = root / "review-listener.sqlite3"
    if queue.is_file():
        with closing(_read_only(queue)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
                settings = dict(db.execute("SELECT key,value FROM settings WHERE key IN ('auto_post','routing_since')"))
    return {"drafts": [public for public, _ in records.values()], "watchPaths": watch,
            "enabled": bool(settings.get("routing_since")), "autoPost": bool(settings.get("auto_post"))}


def jump(request_id, root=SUPPORT):
    if not REQUEST_ID.fullmatch(request_id):
        raise mentionbar_herdr.NavigationError("This review request could not be identified.")
    records, _ = _records(root)
    if request_id not in records:
        raise mentionbar_herdr.NavigationError("Review activity for this request has changed. Refresh MentionBar.")
    route = records[request_id][1]
    if not route:
        raise mentionbar_herdr.NavigationError("This review has no recorded Herdr conversation.")
    return mentionbar_herdr.jump(route)


def main(args):
    try:
        if args == ["snapshot"]:
            result = snapshot()
        elif len(args) == 2 and args[0] == "jump":
            result = jump(args[1])
        else:
            raise mentionbar_herdr.NavigationError("Expected snapshot or jump with a review request ID.")
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, mentionbar_herdr.NavigationError) as exc:
        message = str(exc) if isinstance(exc, mentionbar_herdr.NavigationError) else "Could not read local review activity."
        print(json.dumps({"ok": False, "error": message}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
