"""Append-only private grade snapshots for each reviewed pull request and signed-in account."""

import hashlib
import json
import math
import os
import stat
import time
from pathlib import Path

import mentionbar_artifacts as local
import mentionbar_review_panel as panel
from mentionbar_reviews import SUPPORT


def _digest(*values):
    payload = json.dumps(values, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def _directory(root, create=False):
    path = Path(root) / "review-grade-history"
    if create:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise panel.PanelError("Could not verify the private grade history directory.")
    return path


def _source_id(report):
    return _digest(
        "original",
        report["url"],
        report["viewer"],
        report["request_id"],
        report["head"],
        report["base"],
        report.get("round", 1),
        report.get("rubric"),
        report["passes"],
    )


def _evidence_id(report, source_id):
    return _digest(
        "verified-1",
        source_id,
        report.get("adjudication"),
        report.get("local_checks"),
        report.get("ci"),
        report.get("coverage"),
        report.get("complete_sources"),
        report.get("complete_diff"),
        report.get("evidence_paths"),
    )


def _record_path(directory, url, viewer, identifier):
    return directory / (_digest(url, viewer) + "." + identifier + ".json")


def _source_check(ref):
    return {key: ref[key] for key in ("path", "line", "reason")}


def _original(report):
    source_id = _source_id(report)
    return {
        "id": source_id,
        "sourceID": source_id,
        "stage": "original",
        "requestID": report["request_id"],
        "url": report["url"],
        "viewer": report["viewer"],
        "head": report["head"],
        "base": report["base"],
        "round": report.get("round", 1),
        "recordedAt": report["completed_at"],
        "model": "Claude review panel",
        "checks": [],
        "passes": [
            {
                "dimension": seat["dimension"],
                "grade": seat["grade"],
                "rationale": seat["rationale"],
                "gaps": seat["gaps"],
                "targetAminus": [],
                "checked": [_source_check(c) for c in seat["checked"]],
                "findings": [],
            }
            for seat in report["passes"]
        ],
    }


def _text_fields(row, keys):
    return isinstance(row, dict) and all(isinstance(row.get(k), str) for k in keys)


def _valid_seat(seat, dimension):
    if not _text_fields(seat, ("dimension", "rationale")) or seat["dimension"] != dimension:
        return False
    if "grade" not in seat or (seat["grade"] is not None and seat["grade"] not in panel.GRADES):
        return False
    for key in ("gaps", "targetAminus"):
        if not isinstance(seat.get(key), list) or not all(isinstance(s, str) for s in seat[key]):
            return False
    return (
        isinstance(seat.get("checked"), list)
        and all(
            _text_fields(c, ("path", "reason")) and type(c.get("line")) is int and c["line"] > 0
            for c in seat["checked"]
        )
        and isinstance(seat.get("findings"), list)
        and all(
            _text_fields(f, ("title", "decision", "reason"))
            and f["decision"] in ("accept", "uncertain", "disproved", "duplicate")
            and (f.get("evidence") is None or isinstance(f["evidence"], str))
            for f in seat["findings"]
        )
    )


def _valid(entry, path, url, viewer):
    if not isinstance(entry, dict) or entry.get("url") != url or entry.get("viewer") != viewer:
        return False
    if not all(
        isinstance(entry.get(k), str) and panel.RID.fullmatch(entry[k])
        for k in ("requestID", "sourceID", "id")
    ):
        return False
    if not all(isinstance(entry.get(k), str) and panel.SHA.fullmatch(entry[k]) for k in ("head", "base")):
        return False
    if entry.get("stage") == "original":
        if entry["id"] != entry["sourceID"]:
            return False
    elif entry.get("stage") != "verified" or entry.get("evidenceID") != entry["id"]:
        return False
    return (
        path == _record_path(path.parent, url, viewer, entry["id"])
        and type(entry.get("recordedAt")) in (int, float)
        and math.isfinite(entry["recordedAt"])
        and isinstance(entry.get("model"), str)
        and type(entry.get("round")) is int
        and entry["round"] >= 1
        and isinstance(entry.get("checks"), list)
        and all(_text_fields(c, ("name", "status", "command", "detail")) for c in entry["checks"])
        and isinstance(entry.get("passes"), list)
        and len(entry["passes"]) == len(panel.SEATS)
        and all(_valid_seat(s, d) for s, d in zip(entry["passes"], panel.SEATS))
    )


def persisted(url, viewer, *, root=SUPPORT):
    url, viewer = local.canonical(url), viewer.lower()
    try:
        directory = _directory(root)
    except (OSError, panel.PanelError):
        return []
    result = []
    for path in directory.glob(_digest(url, viewer) + ".*.json"):
        try:
            entry = panel._read(path)
            if _valid(entry, path, url, viewer):
                result.append(entry)
        except (panel.PanelError, AttributeError, TypeError, ValueError):
            continue
    return sorted(result, key=lambda e: (e["recordedAt"], e["stage"], e["id"]))


def entries(report, *, root=SUPPORT, stored=None):
    saved = persisted(report["url"], report["viewer"], root=root) if stored is None else list(stored)
    original = _original(report)
    if not any(e["id"] == original["id"] for e in saved):
        saved.append(original)
    return sorted(saved, key=lambda e: (e["recordedAt"], e["stage"], e["id"]))


def current(report, events):
    source_id = _source_id(report)
    evidence_id = _evidence_id(report, source_id)
    by_id = {e["id"]: e for e in events}
    return by_id.get(evidence_id) or by_id.get(source_id) or _original(report)


def has_verified(report, *, root=SUPPORT):
    evidence = _evidence_id(report, _source_id(report))
    try:
        path = _record_path(_directory(root), report["url"], report["viewer"], evidence)
        return _valid(panel._read(path), path, report["url"], report["viewer"])
    except (OSError, ValueError, TypeError, panel.PanelError):
        return False


def _create(directory, event):
    path = _record_path(directory, event["url"], event["viewer"], event["id"])
    if not _valid(event, path, event["url"], event["viewer"]):
        raise panel.PanelError("Claude's grade snapshot is incomplete.")
    existing = panel._read(path)
    if existing is not None:
        if not _valid(existing, path, event["url"], event["viewer"]):
            raise panel.PanelError("The earlier private grade snapshot could not be verified.")
        return existing
    local._atomic(path, event)
    return event


def archive_original(item, report, *, root=SUPPORT):
    panel._verified(item, report, upgrading=True)
    directory = _directory(root, create=True)
    original = _original(report)
    with panel._exclusive(directory / (original["sourceID"] + ".lock")):
        return _create(directory, original)


def _dispositions(seat, report):
    findings = []
    for number, finding in enumerate(seat["findings"], 1):
        outcome = report["adjudication"][f"{seat['dimension']}/{number}"]
        ref = outcome.get("evidence")
        findings.append(
            {
                "title": finding["title"],
                "decision": outcome["decision"],
                "reason": outcome["reason"],
                "evidence": f"{ref['path']}:{ref['line']}" if ref else None,
            }
        )
    return findings


def regrade(item, report, *, root=SUPPORT, grader=None):
    panel._verified(item, report)
    directory = _directory(root, create=True)
    original = _original(report)
    evidence = _evidence_id(report, original["sourceID"])
    with panel._exclusive(directory / (original["sourceID"] + ".lock")):
        original = _create(directory, original)
        path = _record_path(directory, original["url"], original["viewer"], evidence)
        previous = panel._read(path)
        if previous is not None:
            if not _valid(previous, path, original["url"], original["viewer"]):
                raise panel.PanelError("Could not verify the saved post-verification grade.")
            return previous
        if grader is None:
            from mentionbar_regrade import grade as grader
        response = grader(item, report, root=root)
        if not isinstance(response, dict) or [s["dimension"] for s in response["passes"]] != list(
            panel.SEATS
        ):
            raise panel.PanelError("Claude did not return a grade for every review dimension.")
        passes = []
        for before, revised in zip(report["passes"], response["passes"]):
            if revised["grade"] is not None and revised["grade"] not in panel.GRADES:
                raise panel.PanelError("Claude returned an invalid post-verification grade.")
            checks = [_source_check(c) for c in before["checked"]]
            for c in revised.get("checked", []):
                check = _source_check(c)
                if check not in checks:
                    checks.append(check)
            passes.append(
                {
                    **{
                        key: revised[key]
                        for key in ("dimension", "grade", "rationale", "gaps", "targetAminus")
                    },
                    "checked": checks,
                    "findings": _dispositions(before, report),
                }
            )
        event = {
            **original,
            "stage": "verified",
            "id": evidence,
            "evidenceID": evidence,
            "recordedAt": time.time(),
            "model": response["model"],
            "passes": passes,
            "checks": [
                {key: c.get(key, "") for key in ("name", "status", "command", "detail")}
                for c in report["local_checks"]["checks"]
            ],
        }
        return _create(directory, event)
