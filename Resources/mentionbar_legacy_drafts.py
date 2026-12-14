"""Recognize outstanding decisions from a running 1.5 listener's own Claude conversation."""
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
from datetime import datetime


MAX_SCAN = 16 * 1024 * 1024
SESSION_ID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
OFFER = re.compile(
    r"(?i)(?:\b(?:shall|should|can|may) I\s+|\b(?:want|like) me to\s+|^|\b(?:ready|okay|ok) to\s+)"
    r"(?:post|submit|publish|send)\b[^?\n]{0,190}\?\s*[*_]*\s*$"
)
DECISION = re.compile(
    r"(?i)^\s*(?:(?:yes|yep|yeah|no|nope|skip|dismiss|cancel)(?:\s*[.!?,]|\s*$)"
    r"|(?:please\s+)?(?:do\s+not|don['’]t|never)\s+(?:post|send|submit|publish)\b"
    r"|(?:please\s+)?(?:go ahead and\s+)?(?:post|submit|publish|send)\s+(?:it|that|this|the draft)\b)"
)


def _output(args):
    return subprocess.check_output(args, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   text=True, timeout=4).strip()


def live_source():
    from mentionbar_herdr import capture_for_pid
    root = Path.home() / "Library/Application Support/MentionBar"
    registry = Path.home() / ".claude"
    lock = root / "claude-review-listener.lock"
    try:
        with lock.open("rb") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return None
            except BlockingIOError:
                pass
        for pid in _output(["/usr/sbin/lsof", "-nP", "-t", str(lock)]).split()[:4]:
            if not pid.isdigit():
                continue
            try:
                process = _output(["/bin/ps", "-p", pid, "-o", "ppid=,command="]).split(None, 1)
            except subprocess.CalledProcessError:
                continue
            if len(process) != 2 or not process[1].endswith("/mentionbar_mcp.py --channel"):
                continue
            parent = int(process[0])
            destination = capture_for_pid(parent)
            if not destination:
                continue
            record = json.loads((registry / "sessions" / f"{parent}.json").read_text())
            sid = record.get("sessionId")
            if not isinstance(sid, str) or not SESSION_ID.fullmatch(sid) or sid != destination.get("claude_session"):
                continue
            key = re.sub(r"[^A-Za-z0-9]", "-", record["cwd"])
            path = registry / "projects" / key / f"{sid}.jsonl"
            if path.is_file():
                return path, destination
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError):
        pass
    return None


def _messages(path, sid):
    with path.open("rb") as f:
        if os.fstat(f.fileno()).st_size > MAX_SCAN:
            f.seek(-MAX_SCAN, os.SEEK_END)
            f.readline()
        for line in f:
            if not line.endswith(b"\n") or len(line) > 1024 * 1024:
                continue
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if (isinstance(row, dict) and row.get("sessionId") == sid and not row.get("isSidechain")
                    and row.get("type") in ("user", "assistant") and isinstance(row.get("message"), dict)):
                yield row


def _status(block):
    for part in block.get("content", []):
        if isinstance(part, dict) and part.get("type") == "text":
            try:
                payload = json.loads(part.get("text", ""))
                if isinstance(payload, dict):
                    return payload
            except (ValueError, TypeError):
                pass
    return {}


def legacy_decisions(targets, *, source=None, include_text=False):
    """Return inferred ready decisions only for acknowledged targets lacking an explicit decision."""
    targets = {t["id"]: t for t in targets}
    if not targets:
        return {}
    source = source or live_source()
    if not source:
        return {}
    path, destination = source
    active = None
    acknowledged, calls, offers, messages = set(), {}, {}, {}
    try:
        for row in _messages(path, destination["claude_session"]):
            content = row["message"].get("content", [])
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                kind, author = block.get("type"), row["type"]
                if author == "assistant" and kind == "tool_use":
                    name = block.get("name")
                    args = block.get("input") or {}
                    rid = args.get("request_id") if isinstance(args, dict) else None
                    if name == "mcp__mentionbar__get_review_context":
                        active = rid if rid in targets else None
                    if rid in targets and name in ("mcp__mentionbar__acknowledge_review", "mcp__mentionbar__post_review_feedback"):
                        active = rid
                        calls[block["id"]] = (rid, name)
                elif author == "user" and kind == "tool_result":
                    call = calls.pop(block.get("tool_use_id"), None)
                    if call and not block.get("is_error"):
                        rid, name = call
                        result = _status(block)
                        if name.endswith("acknowledge_review") and result.get("acknowledged") is True:
                            acknowledged.add(rid)
                        if name.endswith("post_review_feedback") and (result.get("status") in ("posted", "already_posted")
                                                                     or result.get("posted") is False):
                            offers.pop(rid, None)
                elif kind == "text" and active and isinstance(block.get("text"), str):
                    text = block["text"].strip()
                    if author == "user" and not row.get("isMeta") and DECISION.search(text):
                        offers.pop(active, None)
                    if author == "assistant":
                        last = text.splitlines()[-1].strip("*_ ") if text else ""
                        if OFFER.search(last) and not re.search(r"(?i)\b(?:nothing|no feedback|no findings) to post\b", text):
                            draft = messages.get(active)
                            if len(text) - len(last) > 100:
                                draft = (row.get("uuid"), block["text"])
                            if not draft or re.search(r"(?i)^(?:no (?:actionable )?(?:issues|findings)|nothing to post)\b", draft[1]):
                                continue
                            timestamp = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp()
                            offers[active] = {"state": "ready", "updated_at": timestamp, "destination": destination,
                                              "message_uuid": draft[0]}
                            if include_text:
                                offers[active]["text"] = draft[1]
                        elif len(text) > 100:
                            messages[active] = (row.get("uuid"), block["text"])
    except (OSError, ValueError, TypeError, KeyError):
        return {}
    return {rid: offer for rid, offer in offers.items() if rid in acknowledged}
