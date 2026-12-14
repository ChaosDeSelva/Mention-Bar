"""Read saved private review grades for pull requests in the MentionBar inbox."""

import json
import math
import os
import sqlite3
import stat
import sys
from collections import defaultdict
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mentionbar_artifacts as artifacts
import mentionbar_grade_history as history
import mentionbar_review_panel as panel
from mentionbar_reviews import SUPPORT


def _requests(root):
    database = root / "review-listener.sqlite3"
    allowed = artifacts.inbox_urls(root)
    grouped = defaultdict(dict)
    if not allowed or not database.is_file() or database.is_symlink():
        return grouped
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='event_targets'"
        ).fetchone():
            return grouped
        for rid, raw in db.execute("SELECT id,target FROM event_targets"):
            try:
                target = json.loads(raw)
                ident = panel._identity(target)
            except (ValueError, TypeError, panel.PanelError):
                continue
            if ident["request_id"] == rid and ident["url"] in allowed:
                grouped[(ident["url"], ident["viewer"])][rid] = target
    return grouped


def _panel(root, target):
    directory = root / "review-panels"
    try:
        info = directory.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            return None
        key = artifacts._key(target["id"], target["head_sha"], target["base_sha"])
        # panel_status can create locks or change permissions. The inbox only reads saved files.
        state = panel._read(directory / (key + ".state"))
        if state is not None and state.get("state") != "complete":
            return None
        report = panel._verified(target, panel._read(directory / (key + ".json")))
        if math.isfinite(report["completed_at"]) and all(
            p["grade"] is None or p["grade"] in panel.GRADES for p in report["passes"]
        ):
            return report
    except (FileNotFoundError, ValueError, KeyError, TypeError, AttributeError, panel.PanelError):
        return None


def _group(root, url, viewer, requests):
    stored = history.persisted(url, viewer, root=root)
    timeline = {e["id"]: e for e in stored}
    selected = {}
    for rid, target in requests.items():
        report = _panel(root, target)
        if report is not None:
            events = history.entries(report, root=root, stored=stored)
            timeline.update((e["id"], e) for e in events)
            selected[rid] = (history.current(report, events), report)
        else:
            matching = [
                e
                for e in stored
                if e["requestID"] == rid
                and e["head"] == target["head_sha"]
                and e["base"] == target["base_sha"]
            ]
            if matching:
                selected[rid] = (max(matching, key=lambda e: (e["round"], e["recordedAt"], e["id"])), None)
    return sorted(
        timeline.values(), key=lambda e: (e["recordedAt"], e["stage"] == "verified", e["id"])
    ), selected


def _summary(entry, timeline):
    return {
        **{k: entry[k] for k in ("requestID", "url", "head", "base", "viewer")},
        "completedAt": entry["recordedAt"],
        "historyCount": len(timeline),
        "currentEntryID": entry["id"],
        "passes": [{"dimension": p["dimension"], "grade": p["grade"]} for p in entry["passes"]],
    }


def snapshot(root=SUPPORT):
    root = Path(root)
    database = root / "review-listener.sqlite3"
    latest = {}
    for (url, viewer), requests in _requests(root).items():
        timeline, selected = _group(root, url, viewer, requests)
        for entry, report in selected.values():
            key = (url, entry["head"], entry["base"], viewer)
            order = (report["completed_at"] if report else entry["recordedAt"], entry["requestID"])
            if key not in latest or latest[key][0] < order:
                latest[key] = (order, _summary(entry, timeline))
    return {
        "reports": [row for _, row in sorted(latest.values(), key=lambda v: v[0], reverse=True)],
        "watchPaths": [
            str(p)
            for p in (
                root,
                root / "inbox.json",
                root / "review-panels",
                root / "review-grade-history",
                database,
                str(database) + "-wal",
            )
        ],
    }


def _detail(entry):
    return {
        "id": entry["id"],
        "phase": entry["stage"],
        "completedAt": entry["recordedAt"],
        **{k: entry[k] for k in ("head", "base", "round", "model")},
        "passes": [
            dict(p, checked=p.get("checked", []), findings=p.get("findings", [])) for p in entry["passes"]
        ],
        "checks": entry.get("checks", []),
    }


def _legacy_verification(result, report):
    for seat, detail in zip(report["passes"], result["passes"]):
        findings = []
        for index, finding in enumerate(seat["findings"], 1):
            decision = report["adjudication"][f"{seat['dimension']}/{index}"]
            ref = decision.get("evidence")
            findings.append(
                {
                    "title": finding["title"],
                    "decision": decision["decision"],
                    "reason": decision["reason"],
                    "evidence": f"{ref['path']}:{ref['line']}" if ref else None,
                }
            )
        detail["findings"] = findings
    result["checks"] = [
        {k: c[k] for k in ("name", "status", "detail", "command")} for c in report["local_checks"]["checks"]
    ]


def show(request_id, root=SUPPORT):
    if not panel.RID.fullmatch(request_id):
        raise panel.PanelError("Invalid review request ID.")
    root = Path(root)
    for (url, viewer), requests in _requests(root).items():
        if request_id not in requests:
            continue
        timeline, selected = _group(root, url, viewer, requests)
        if request_id in selected:
            entry, report = selected[request_id]
            detail = _detail(entry)
            result = dict(
                _summary(entry, timeline),
                passes=detail["passes"],
                checks=detail["checks"],
                history=[_detail(e) for e in timeline],
            )
            if report and entry["stage"] == "original":
                _legacy_verification(result, report)
            return result
    raise panel.PanelError("The saved grades for this review are unavailable. Refresh MentionBar.")


def main(args):
    try:
        if args == ["list"]:
            result = snapshot()
        elif len(args) == 2 and args[0] == "show":
            result = show(args[1])
        else:
            raise panel.PanelError("Expected list or show with a review request ID.")
    except (
        panel.PanelError,
        artifacts.ArtifactError,
        OSError,
        sqlite3.Error,
        KeyError,
        ValueError,
        TypeError,
    ) as exc:
        message = (
            str(exc)
            if isinstance(exc, (panel.PanelError, artifacts.ArtifactError))
            else "Could not read the saved review grades."
        )
        print(json.dumps({"error": message}))
        return 1
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
