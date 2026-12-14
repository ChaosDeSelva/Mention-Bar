"""Validate and ground the diagrams in a private PR explainer."""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from mentionbar_reviews import ReviewError


PLAIN_GUIDE = """
Write the top level for a colleague who uses the product and has never written code. Apply that
standard to ALL six fields: title, summary, before, after, every step title/detail, and takeaway.
Keep the actors, permissions, exceptions and outcomes faithful to the supplied evidence. Use a real
product name when it helps a reader recognize what they use. Explain an unfamiliar feature by what
a person can do with it. For an internal improvement with no visible change, say who benefits and
how; never promise a new screen, a faster result, a rollout or an action the source does not show.

Title: describe the difference in everyday words. Summary: two or three short sentences about
what happened before and what changes. Before and after: give each side the same concrete example,
if one is supported. Steps: two to five short stages of a simple story. Give each stage a short
action label and one short sentence about who does what and what happens next. The story may
describe what the app does; a person need not perform every step. Takeaway: one practical consequence.
Prefer a precise ordinary verb such as "shows", "checks", "saves", "skips" or "asks you to reload".

Keep implementation names and engineering vocabulary in the technical deep dive. Do not copy
field/flag names, file paths, function names, database terms, raw error codes, abbreviations or
sentences from the patch into these six fields. Translate the idea itself. For example, a reader
needs to know "the app checks which text people are allowed to find" rather than how a database
transaction works. If an edit uses an old copy, say whose edit could be lost and what happens,
without naming a version field. Do not insert either example unless this PR actually supports it.
Read every diagram label and detail on its own before returning: a reader should understand it
without knowing what an indexer, scope, schema, target, payload, transaction or revision token is.
Avoid jargon with definitions in parentheses; describe the action directly. Keep limitations true.
"""

GUIDE = PLAIN_GUIDE + """
Then add a technical object with overview, details, diagrams, and limits. The technical overview
explains the mechanism for an engineer. Supply 2–4 details, each {title,text,files}; files is a list
of exact repository-relative paths from the supplied evidence. Name real functions, conditions,
storage changes and failure behavior when evidenced. Include a short limits statement.
Use pinned source excerpts to explain downstream behavior in unchanged files when they establish it.
For diagrams, provide two distinct small directed graphs when the source supports them: for example
control flow with decisions, and a data lifecycle across components. One is enough for a genuinely
simple change. Each diagram is {title,nodes,edges}. Give 2–8 connected nodes with unique lowercase
ASCII ids and descriptive labels. Node shape kind is process, code, data, or decision.
Each edge is {from,to,label}, references real node ids and explains the transition (such as a condition
or transferred value). Use 1–12 edges. Label both branches of a decision if the source shows them.
Graphs must explain this PR's actual behavior. Do not invent branches, services or tests. Use different
perspectives, not the same flow relabeled. Keep node and edge labels below 55 characters.
"""


_IMPLEMENTATION_TEXT = re.compile(
    r"`|\b[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+\b|\b[a-z][a-z0-9]*[A-Z][a-zA-Z0-9]*\b"
    r"|\b[\w./-]+\.(?:go|rb|py|tsx?|jsx?|sql|ya?ml|json|swift)\b|\b\w+\(\)"
    r"|\b(?:src|lib|packages|services|tests|Resources)/[\w./-]+|\bHTTP [45]\d\d\b"
    r"|(?i:\bread[- ]only (?:database )?transaction\b|\bfail(?:s)? closed\b|\b(?:org|tenant)[- ]scoped\b"
    r"|\b(?:database|org(?:anization)?[’']s) schema\b|\bprimary key\b)"
)


def validate_plain_overview(content, error):
    fields = [(key, content[key]) for key in ("title", "summary", "before", "after", "takeaway")]
    for index, step in enumerate(content["steps"], 1):
        fields.extend((f"step {index} {key}", step[key]) for key in ("title", "detail"))
    for name, text in fields:
        for match in _IMPLEMENTATION_TEXT.finditer(text):
            if match.group() not in ("macOS", "iCloud", "iPhone", "iPad", "iOS", "iPadOS"):
                raise error(f"The beginner {name} uses implementation wording ({match.group()}). "
                            "Explain the action and its result in ordinary language.")
    return content


def read_snippets(url, head, files):
    from mentionbar_review_source import _local_objects, _read

    objects = _local_objects("/".join(url.split("/")[3:5]), Path.home() / "Code")
    if not objects:
        return []
    snippets = []
    remaining = 22000
    for file in files[:10]:
        path = file.get("filename", "")
        hunks = re.findall(r"(?m)^@@ -\d+(?:,\d+)? \+(\d+)", file.get("patch", ""))
        starts = [max(1, int(n) - 12) for n in hunks[:2]] or [1]
        for start in dict.fromkeys(starts):
            try:
                block = _read(objects.parent, head, path, start, 55)
            except (OSError, ValueError, ReviewError):
                continue
            excerpt = block["content"][: min(2800, remaining)]
            if excerpt:
                snippets.append({"file": path, "start": start, "source": excerpt})
                remaining -= len(excerpt)
            if remaining <= 0:
                return snippets
    return snippets


def _matching_review(root, url, head, base):
    from mentionbar_review_panel import PanelError, panel_status

    if not (root / "review-panels").is_dir():
        return None
    uri = (root / "review-listener.sqlite3").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
        rows = db.execute(
            """SELECT target FROM event_targets
               WHERE lower(json_extract(target, '$.url')) = ?
                 AND json_extract(target, '$.head_sha') = ? AND json_extract(target, '$.base_sha') = ?
               ORDER BY rowid DESC LIMIT 12""",
            (url, head, base),
        ).fetchall()
    for row in rows:
        try:
            status = panel_status(json.loads(row[0]), root=root)
        except (PanelError, ValueError, TypeError, KeyError, AttributeError, OSError):
            continue
        if status["state"] == "complete":
            return status["report"]
    return None


def read_review_snippets(root, url, head, base, extra=()):
    """Use a completed panel only to locate source. Every excerpt comes from pinned Git objects."""
    from mentionbar_review_source import _source_lines

    try:
        report = _matching_review(Path(root), url, head, base)
    except (sqlite3.Error, OSError, ValueError):
        return []
    if not report:
        return []
    key = hashlib.sha256(report["repository"].lower().encode()).hexdigest()
    repo = Path(root) / "review-sources" / key / "objects.git"
    if not repo.is_dir():
        return []
    named = {p for p in report.get("evidence_paths", []) if isinstance(p, str)}
    references = [ref for ref in extra if ref.get("path") in named]
    for entry in report["passes"]:
        references.extend(entry["checked"])
        references.extend(f.get("corroborating") for f in entry.get("findings", []))
    references.extend(row.get("evidence") for row in report.get("adjudication", {}).values())
    references = [r for r in references if isinstance(r, dict) and isinstance(r.get("path"), str)]
    references.sort(key=lambda r: r.get("path") not in named)
    excerpts, seen, source = [], set(), {}
    for ref in references:
        path, line, quote = (ref.get(key) for key in ("path", "line", "quote"))
        if not isinstance(path, str) or type(line) is not int or line < 1:
            continue
        if not isinstance(quote, str) or not quote.strip() or (path, line) in seen:
            continue
        if path not in source:
            try:
                source[path] = _source_lines(repo, head, path)
            except (ReviewError, OSError):
                source[path] = []
        lines = source[path]
        if line > len(lines) or quote not in lines[line - 1]:
            continue
        start, end = max(1, line - 5), min(len(lines), line + 6)
        snippet = "\n".join(lines[start - 1 : end])
        if len(snippet) > 2200:
            continue
        excerpts.append({"file": path, "start": start, "source": snippet})
        seen.update((path, n) for n in range(start, end + 1))
        if len(excerpts) == 18:
            break
    return excerpts


def validate(value, plain, error, paths=None):
    def require(ok, message):
        if not ok:
            raise error(message)

    require(isinstance(value, dict), "The technical deep dive is missing.")
    result = {"overview": plain(value.get("overview"), 1800), "limits": plain(value.get("limits"), 900)}
    details = value.get("details")
    require(isinstance(details, list) and 2 <= len(details) <= 4, "Provide two to four technical details.")
    result["details"] = []
    for detail in details:
        require(isinstance(detail, dict), "Invalid technical detail.")
        files = detail.get("files")
        require(isinstance(files, list) and len(files) <= 4, "Use up to four source paths per detail.")
        files = list(dict.fromkeys(plain(f, 512) for f in files))
        require(
            all(
                not p.startswith("/")
                and all(c not in ("", ".", "..") for c in p.split("/"))
                and (paths is None or p in paths)
                for p in files
            ),
            "A source reference is outside the supplied PR files.",
        )
        result["details"].append(
            {
                "title": plain(detail.get("title"), 140),
                "text": plain(detail.get("text"), 1400),
                "files": files,
            }
        )
    diagrams = value.get("diagrams")
    require(isinstance(diagrams, list) and 1 <= len(diagrams) <= 2, "Provide one or two distinct flowcharts.")
    result["diagrams"] = []
    for diagram in diagrams:
        require(isinstance(diagram, dict), "Invalid flowchart.")
        nodes, edges = diagram.get("nodes"), diagram.get("edges")
        require(
            isinstance(nodes, list)
            and 2 <= len(nodes) <= 8
            and isinstance(edges, list)
            and 1 <= len(edges) <= 12,
            "Each flowchart needs two to eight nodes and one to twelve edges.",
        )
        ids, clean_nodes, clean_edges = set(), [], []
        for node in nodes:
            require(isinstance(node, dict), "Invalid flowchart node.")
            key, kind = node.get("id"), node.get("kind")
            require(
                isinstance(key, str)
                and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", key)
                and key not in ids
                and kind in ("process", "decision", "data", "code"),
                "Invalid or repeated flowchart node.",
            )
            ids.add(key)
            clean_nodes.append({"id": key, "kind": kind, "label": plain(node.get("label"), 70)})
        neighbors = {key: set() for key in ids}
        for edge in edges:
            require(isinstance(edge, dict), "Invalid flowchart edge.")
            a, b = edge.get("from"), edge.get("to")
            require(
                isinstance(a, str) and isinstance(b, str) and a in ids and b in ids,
                "An edge points to an unknown node.",
            )
            neighbors[a].add(b)
            neighbors[b].add(a)
            clean_edges.append({"from": a, "to": b, "label": plain(edge.get("label"), 70)})
        seen, todo = set(), [next(iter(ids))]
        while todo:
            current = todo.pop()
            if current not in seen:
                seen.add(current)
                todo.extend(neighbors[current] - seen)
        require(seen == ids, "A technical flowchart contains disconnected nodes.")
        result["diagrams"].append(
            {"title": plain(diagram.get("title"), 100), "nodes": clean_nodes, "edges": clean_edges}
        )
    return result
