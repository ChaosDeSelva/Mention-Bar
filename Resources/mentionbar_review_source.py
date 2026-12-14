"""Read a GitHub review's pinned Git objects, checks and private review-gate state."""

import configparser
import fcntl
import hashlib
import json
import os
import re
import selectors
import shlex
import stat
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from mentionbar_reviews import LOGIN, PR_URL, SHA, SUPPORT, ReviewError, gh_executable, gh_read


GIT = "/usr/bin/git"
SAFE_PATH = "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin"
REMOTE = re.compile(
    r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([\w.-]+/[\w.-]+)", re.I | re.ASCII
)


def _environment():
    return {
        **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_PAGER": "cat",
        "GH_PROMPT_DISABLED": "1",
        "LC_ALL": "C",
        "PATH": SAFE_PATH,
    }


def _git(*args, repo=None, limit=1_000_000, timeout=40, ok=(0,), cwd=None):
    cmd = [
        GIT,
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.attributesFile=/dev/null",
        "-c",
        "protocol.allow=never",
        "-c",
        "protocol.https.allow=always",
        "--literal-pathspecs",
    ]
    if repo is not None:
        cmd.append("--git-dir=" + str(repo))
    try:
        with subprocess.Popen(
            [*cmd, *map(str, args)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=cwd,
            env=_environment(),
        ) as proc:
            end = time.monotonic() + timeout
            data = bytearray()
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(proc.stdout, selectors.EVENT_READ)
                    while True:
                        if not selector.select(max(0, end - time.monotonic())):
                            raise ReviewError("Reading the pinned Git repository timed out.")
                        part = os.read(proc.stdout.fileno(), min(65_536, limit + 1 - len(data)))
                        if not part:
                            break
                        data.extend(part)
                        if len(data) > limit:
                            proc.kill()
                            return bytes(data[:limit]), True
                if proc.wait(timeout=max(0.01, end - time.monotonic())) not in ok:
                    raise ReviewError("Git could not read the pinned repository objects.")
                return bytes(data), False
            finally:
                if proc.poll() is None:
                    proc.kill()
    except (OSError, subprocess.SubprocessError):
        raise ReviewError("Git could not read the pinned repository objects.") from None


def _validate(item):
    url = PR_URL.fullmatch(str(item.get("url", "")))
    if (
        not url
        or url[2] in (".", "..")
        or f"{url[1]}/{url[2]}".lower() != str(item.get("repository", "")).lower()
        or type(item.get("number")) is not int
        or int(url[3]) != item["number"]
        or not SHA.fullmatch(str(item.get("head_sha", "")))
        or not SHA.fullmatch(str(item.get("base_sha", "")))
        or not LOGIN.fullmatch(str(item.get("viewer", "")))
    ):
        raise ReviewError("This review does not identify a pinned GitHub pull request.")


def _live(item):
    _validate(item)
    owner, repo = item["repository"].split("/")
    query = (
        "query MentionBarPinnedSource { viewer {login} "
        f'repository(owner:"{owner}",name:"{repo}") {{ pullRequest(number:{item["number"]}) '
        "{ title body headRefOid baseRefOid baseRefName headRefName url } } }"
    )
    data = gh_read(["graphql", "-f", "query=" + query], partial_graphql=True)["data"]
    pr = (data.get("repository") or {}).get("pullRequest") or {}
    if (
        (data.get("viewer") or {}).get("login", "").lower() != item["viewer"].lower()
        or pr.get("url", "").lower() != item["url"].lower()
        or (pr.get("headRefOid"), pr.get("baseRefOid")) != (item["head_sha"], item["base_sha"])
    ):
        raise ReviewError("The GitHub account or PR revision changed before source verification.")
    return pr


@contextmanager
def _lock(path):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _local_objects(repository, projects):
    if not projects.is_dir():
        return None
    for project in sorted(projects.iterdir()):
        base = project / ".git"
        try:
            config = configparser.RawConfigParser(strict=False)
            with (base / "config").open() as stream:
                config.read_file(stream)
            remote = REMOTE.fullmatch(config.get('remote "origin"', "url").rstrip("/"))
            if (
                remote
                and remote[1].removesuffix(".git").lower() == repository.lower()
                and (base / "objects").is_dir()
            ):
                return (base / "objects").resolve()
        except (OSError, configparser.Error, UnicodeError):
            continue
    return None


def _private(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ReviewError("Could not verify MentionBar's private Git storage.")
    path.chmod(0o700)
    return path


def _fetch(item, repo, commits, depth):
    url = "https://github.com/" + item["repository"] + ".git"
    credential = "!" + shlex.quote(gh_executable()) + " auth git-credential"
    _git(
        "-c",
        "credential.helper=",
        "-c",
        "credential.helper=" + credential,
        "fetch",
        "--no-tags",
        "--no-recurse-submodules",
        "--no-auto-maintenance",
        f"--depth={depth}",
        url,
        *commits,
        repo=repo,
        timeout=150,
    )


def _objects(item, root):
    _validate(item)
    key = hashlib.sha256(item["repository"].lower().encode()).hexdigest()
    folder = _private(_private(Path(root) / "review-sources") / key)
    repo = folder / "objects.git"
    with _lock(folder / "objects.lock"):
        if not (repo / "HEAD").is_file():
            _git("init", "--bare", "--template=", repo)
        alternates = repo / "objects/info/alternates"
        if not alternates.exists():
            local = _local_objects(item["repository"], Path.home() / "Code")
            if local and "\n" not in str(local):
                alternates.write_text(str(local) + "\n")
        commits = sorted({item["head_sha"], item["base_sha"]})
        try:
            for sha in commits:
                if _git("cat-file", "-t", sha, repo=repo)[0].strip() != b"commit":
                    raise ReviewError("Missing pinned commit.")
        except ReviewError:
            _fetch(item, repo, commits, depth=50)
        if (repo / "shallow").exists():
            # The trusted gate compares with merge-base. Deepen only repositories whose pinned histories have not met.
            for depth in (250, 1500):
                if _git("merge-base", item["head_sha"], item["base_sha"], repo=repo, ok=(0, 1))[0]:
                    break
                _fetch(item, repo, commits, depth=depth)
        for sha in commits:
            _git("update-ref", "refs/mentionbar/" + sha, sha, repo=repo)
    return repo


def prepare(item, *, root=SUPPORT):
    _live(item)
    return _objects(item, root)


def _path(path):
    if (
        not isinstance(path, str)
        or not path
        or len(path) > 1024
        or path.startswith("/")
        or any(ord(c) < 32 for c in path)
        or any(p in ("", ".", "..") for p in path.split("/"))
    ):
        raise ReviewError("Choose a repository-relative source path.")
    return path


def _source_lines(repo, sha, path):
    _path(path)
    entry = _git("ls-tree", "-z", sha, "--", path, repo=repo, limit=2048)[0]
    meta, _, actual = entry.partition(b"\t")
    mode = meta.split()
    if len(mode) != 3 or mode[0] not in (b"100644", b"100755") or actual != path.encode() + b"\0":
        raise ReviewError("This path is not a regular file at the pinned commit.")
    blob, clipped = _git("cat-file", "blob", mode[2].decode(), repo=repo, limit=2 * 1024 * 1024)
    if clipped or b"\0" in blob:
        raise ReviewError("The pinned file is binary or exceeds the 2 MiB source limit.")
    try:
        return blob.decode("utf-8").removesuffix("\n").split("\n") if blob else []
    except UnicodeError:
        raise ReviewError("The pinned file is not UTF-8 text.") from None


def _read(repo, sha, path, start, lines):
    if type(start) is not int or start < 1 or type(lines) is not int or not 1 <= lines <= 300:
        raise ReviewError("Choose a positive start line and between 1 and 300 lines.")
    text = _source_lines(repo, sha, path)
    chunk = "\n".join(text[start - 1 : start - 1 + lines])
    return {
        "path": path,
        "revision": sha,
        "start_line": start,
        "content": chunk[:24_000],
        "total_lines": len(text),
        "truncated": len(chunk) > 24_000 or start - 1 + lines < len(text),
    }


def read_source(item, path, start_line=1, lines=160):
    return _read(prepare(item), item["head_sha"], path, start_line, lines)


def _search(repo, sha, query, path_prefix):
    if not isinstance(query, str) or not query.strip() or len(query) > 200 or any(ord(c) < 32 for c in query):
        raise ReviewError("Choose a literal search string between 1 and 200 characters.")
    if path_prefix:
        _path(path_prefix)
    raw, clipped = _git(
        "grep",
        "-I",
        "-F",
        "-n",
        "-z",
        "--no-textconv",
        "-e",
        query,
        sha,
        "--",
        *([path_prefix] if path_prefix else []),
        repo=repo,
        limit=120_000,
        ok=(0, 1),
    )
    matches = []
    for line in raw.splitlines():
        parts = line.split(b"\0", 2)
        if len(parts) != 3 or not parts[1].isdigit():
            continue
        filename = parts[0].decode("utf-8", "replace").removeprefix(sha + ":")
        matches.append(
            {"path": filename, "line": int(parts[1]), "text": parts[2].decode("utf-8", "replace")[:350]}
        )
        if len(matches) == 41:
            break
    return {
        "query": query,
        "revision": sha,
        "matches": matches[:40],
        "truncated": clipped or len(matches) > 40,
    }


def search_source(item, query, path_prefix=""):
    return _search(prepare(item), item["head_sha"], query, path_prefix)


def checks(item):
    _validate(item)
    sha = item["head_sha"]
    path = f"repos/{item['repository']}/commits/{sha}"
    result = {"head": sha, "status": "unavailable", "complete": False, "checks": []}
    try:
        runs = gh_read(
            [
                "--method",
                "GET",
                "--paginate",
                path + "/check-runs?per_page=100",
                "--jq",
                "[.check_runs[] | {name,status,conclusion,url:.html_url,head:.head_sha}] | @json",
            ]
        )
        statuses = gh_read(
            [
                "--method",
                "GET",
                "--paginate",
                path + "/statuses?per_page=100",
                "--jq",
                "[.[] | {name:.context,status:.state,conclusion:.state,url:.target_url,id}] | @json",
            ]
        )
    except ReviewError:
        return result
    all_checks = [r for page in runs for r in page if r.get("head") == sha]
    legacy = {}
    for page in statuses:
        for check in page:
            name = check.get("name")
            if name and check.get("id", 0) > legacy.get(name, {}).get("id", -1):
                legacy[name] = check
    all_checks.extend(legacy.values())
    result["checks"] = [
        {k: r.get(k) for k in ("name", "status", "conclusion", "url")} for r in all_checks[:200]
    ]
    result["complete"] = len(all_checks) <= 200 and bool(all_checks)
    conclusions = {(r.get("conclusion") or "").lower() for r in all_checks}
    if conclusions & {
        "failure",
        "error",
        "timed_out",
        "cancelled",
        "stale",
        "action_required",
        "startup_failure",
    }:
        result["status"] = "failure"
    elif conclusions & {"", "pending"} or any(
        r.get("status") in ("queued", "in_progress", "requested") for r in all_checks
    ):
        result["status"] = "pending"
    elif "success" in conclusions and conclusions <= {"success", "neutral", "skipped"}:
        result["status"] = "success"
    return result


def _discussion(item):
    owner, repo = item["repository"].split("/")
    selection = """
        comments(last:20) { pageInfo {hasPreviousPage} nodes {author {login} body url} }
        reviews(last:20) { pageInfo {hasPreviousPage} nodes {author {login} body url state} }
        reviewThreads(last:20) { pageInfo {hasPreviousPage} nodes {
            path line isResolved isOutdated comments(last:5) {
                pageInfo {hasPreviousPage} nodes {author {login} body url} } } }
    """
    query = (
        f'query MentionBarReviewDiscussion {{ repository(owner:"{owner}",name:"{repo}") '
        f"{{ pullRequest(number:{item['number']}) {{ headRefOid {selection} }} }} }}"
    )
    try:
        response = gh_read(["graphql", "-f", "query=" + query], partial_graphql=True)
        pr = (response["data"].get("repository") or {}).get("pullRequest") or {}
        if pr.get("headRefOid") != item["head_sha"]:
            raise ReviewError("PR discussion was unavailable at the pinned head.")
        items, budget = [], 35_000
        complete = not response.get("errors")
        for kind in ("comments", "reviews", "reviewThreads"):
            group = pr.get(kind)
            if not isinstance(group, dict):
                complete = False
                continue
            complete &= not group["pageInfo"]["hasPreviousPage"]
            for entry in group["nodes"]:
                comments = entry["comments"] if kind == "reviewThreads" else {"nodes": [entry]}
                complete &= not comments.get("pageInfo", {}).get("hasPreviousPage", False)
                for c in comments["nodes"]:
                    body = c.get("body") or ""
                    if not body.strip() and not c.get("state"):
                        continue
                    excerpt = body[: min(1500, budget)]
                    complete &= len(excerpt) == len(body)
                    budget -= len(excerpt)
                    if not excerpt and body:
                        continue
                    items.append(
                        {
                            "kind": kind,
                            "actor": (c.get("author") or {}).get("login"),
                            "body": excerpt,
                            "state": c.get("state"),
                            "url": c.get("url"),
                            "path": entry.get("path"),
                            "line": entry.get("line"),
                            "resolved": entry.get("isResolved"),
                            "outdated": entry.get("isOutdated"),
                        }
                    )
        return {"complete": complete, "items": items}
    except (KeyError, TypeError, ReviewError):
        return {"complete": False, "items": []}


def _repo_context(repo, sha, paths):
    directories = {""}
    for path in paths:
        directories.update(str(p) for p in Path(path).parents if str(p) != ".")
    guidance = []
    for directory in sorted(directories, key=lambda p: (len(p), p)):
        for name in (
            "AGENTS.md",
            "CLAUDE.md",
            *((".github/CODEOWNERS", "CODEOWNERS") if not directory else ()),
        ):
            path = str(Path(directory) / name)
            try:
                block = _read(repo, sha, path, 1, 80)
            except ReviewError:
                continue
            guidance.append(
                {
                    **block,
                    "content": block["content"][:3000],
                    "truncated": block["truncated"] or len(block["content"]) > 3000,
                }
            )
            if len(guidance) >= 10:
                break
        if len(guidance) >= 10:
            break
    history, _ = _git(
        "log",
        "--no-show-signature",
        "--max-count=8",
        "--format=%H%x09%an%x09%s",
        sha,
        "--",
        *paths[:70],
        repo=repo,
        limit=5000,
    )
    return {"guidance": guidance, "recent_history": history.decode("utf-8", "replace").splitlines()}


def _test_context(repo, sha, paths):
    stems = list(
        dict.fromkeys(path[:-3] for path in paths if path.endswith(".go") and not path.endswith("_test.go"))
    )[:6]
    catalog, excerpts = [], []
    budget = 48_000
    for stem in stems:
        for suffix in ("_test.go", "_integration_test.go"):
            path = stem + suffix
            try:
                lines = _source_lines(repo, sha, path)
            except ReviewError:
                continue
            cases = [
                (i, m[1])
                for i, line in enumerate(lines)
                if (m := re.match(r"^func\s+(Test[A-Z0-9_][A-Za-z0-9_]*)\s*\(", line))
            ]
            for i, name in cases[:100]:
                if len(catalog) >= 200:
                    return catalog, excerpts
                catalog.append({"path": path, "line": i + 1, "name": name})
                if budget < 350 or len(excerpts) >= 80:
                    continue
                # Start at each declaration, including tests far beyond the first file preview.
                body = lines[i : i + 32]
                closing = next((n for n, s in enumerate(body[1:], 1) if s == "}"), None)
                if closing is not None:
                    body = body[: closing + 1]
                text = "\n".join(body)
                excerpt = text[: min(1500, budget)]
                excerpts.append(
                    {
                        "path": path,
                        "revision": sha,
                        "start_line": i + 1,
                        "content": excerpt,
                        "total_lines": len(lines),
                        "truncated": closing is None or len(excerpt) < len(text),
                    }
                )
                budget -= len(excerpt)
    return catalog, excerpts


def context_pack(item, *, evidence_paths=(), root=SUPPORT):
    metadata = _live(item)
    repo = _objects(item, root)
    head, base = item["head_sha"], item["base_sha"]
    ancestor = _git("merge-base", head, base, repo=repo)[0].decode().strip()
    changed, clipped = _git(
        "diff",
        "--no-ext-diff",
        "--no-renames",
        "--name-status",
        "-z",
        ancestor,
        head,
        repo=repo,
        limit=128_000,
    )
    fields = changed.split(b"\0")
    changes = [(k.decode(), p.decode("utf-8", "replace")) for k, p in zip(fields[::2], fields[1::2]) if p]
    diff, files, missing = [], [], []
    remaining = 105_000
    for status, path in changes[:70]:
        if remaining <= 0:
            break
        patch, cut = _git(
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            ancestor,
            head,
            "--",
            path,
            repo=repo,
            limit=min(16_000, remaining),
        )
        remaining -= len(patch)
        txt = patch.decode("utf-8", "replace")
        binary = any(s.startswith(("Binary files ", "GIT binary patch")) for s in txt.splitlines())
        diff.append(
            {
                "filename": path,
                "status": {"A": "added", "D": "removed", "M": "modified"}.get(status, status),
                "patch": txt,
                "truncated": cut or binary,
                "additions": sum(s.startswith("+") and not s.startswith("+++") for s in txt.splitlines()),
                "deletions": sum(s.startswith("-") and not s.startswith("---") for s in txt.splitlines()),
            }
        )
    # Rank unchanged package neighbors by references to identifiers from the patch.
    addition_lines = "\n".join(
        s[1:]
        for d in diff
        for s in d["patch"].splitlines()
        if s.startswith(("+", "-")) and not s.startswith(("+++", "---"))
    )
    symbols = sorted(
        set(re.findall(r"\b[A-Z][A-Za-z0-9_]{5,}\b", addition_lines)), key=lambda s: (-len(s), s)
    )[:15]
    paths = [d["filename"] for d in diff if d["status"] != "removed"]
    dirs = sorted({p.rpartition("/")[0] for p in paths if "/" in p})[:6]
    scores = {}
    if symbols and dirs:
        args = [arg for s in symbols for arg in ("-e", s)]
        raw, _ = _git(
            "grep",
            "-I",
            "-l",
            "-z",
            "-F",
            "--no-textconv",
            *args,
            head,
            "--",
            *dirs,
            repo=repo,
            limit=40_000,
            ok=(0, 1),
        )
        for match in raw.decode("utf-8", "replace").split("\0"):
            path = match.removeprefix(head + ":")
            if path and path not in paths and not re.search(r"(?:_test\.|\.test\.|/test/)", path):
                scores[path] = 1 + int(path.rpartition("/")[0] in dirs)
    nearby = sorted(scores, key=lambda s: (-scores[s], s))
    complete_source = True
    requested = list(dict.fromkeys([*evidence_paths, *paths, *nearby[:6]]))
    for path in requested[:22]:
        try:
            block = _read(repo, head, path, 1, 280)
            files.append(block)
            if path in evidence_paths and block["truncated"]:
                following = block["start_line"] + len(block["content"].split("\n"))
                block = _read(repo, head, path, following, 220)
                files.append(block)
            complete_source &= not block["truncated"]
        except ReviewError:
            missing.append(path)
    full_diff = not clipped and len(diff) == len(changes) and all(not d["truncated"] for d in diff)
    catalog, test_excerpts = _test_context(repo, head, [*evidence_paths, *paths])
    files.extend(test_excerpts)
    return {
        "repository": item["repository"],
        "number": item["number"],
        "url": item["url"],
        "viewer": item["viewer"],
        "title": metadata["title"],
        "description": metadata["body"],
        "head": head,
        "base": base,
        "merge_base": ancestor,
        "repo_dir": str(repo),
        "files": files,
        "diff": diff,
        "ci": checks(item),
        "complete_diff": full_diff,
        "neighboring_go_tests": catalog,
        "neighboring_go_test_scope": "Conventional unit and integration test neighbors of up to six inspected Go implementations. Up to 200 declarations and 48,000 characters of excerpts.",
        "repository_context": _repo_context(repo, head, paths),
        "discussion": _discussion(item),
        "complete_sources": complete_source and not missing and len(requested) <= 22,
        "coverage": f"{len(diff)} of {len(changes)} changed files have diff excerpts. "
        f"{len(files)} pinned source excerpts are attached. "
        f"{sum(1 for d in diff if d['truncated'])} patches are incomplete. "
        f"{len(missing)} source files were unavailable. All line numbers refer to the pinned head.",
    }


def review_gate(item, *, mark=False, root=SUPPORT):
    head, base = item["head_sha"], item["base_sha"]
    result = {"head": head, "base": base, "status": "unavailable"}
    hook = Path.home() / ".claude/hooks/review-gate.sh"
    try:
        info = hook.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ReviewError("The local review gate is not an owner-controlled file.")
        repo = prepare(item, root=root)
        identity = [item.get("id"), item["viewer"].lower(), item["url"].lower(), head, base]
        folder = _private(repo.parent / ("gate-" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()))
        checkout, home = folder / "checkout", _private(folder / "home")
        with _lock(folder / "gate.lock"):
            if not (checkout / ".git/HEAD").exists():
                _git("init", "--template=", checkout)
            gd = checkout / ".git"
            (gd / "objects/info/alternates").write_text(str(repo / "objects") + "\n")
            if (repo / "shallow").is_file():
                (gd / "shallow").write_bytes((repo / "shallow").read_bytes())
            elif (gd / "shallow").exists():
                (gd / "shallow").unlink()
            _git("symbolic-ref", "HEAD", f"refs/heads/mentionbar/review-{item['number']}", cwd=checkout)
            _git("update-ref", "HEAD", head, cwd=checkout)
            _git("update-ref", "refs/remotes/origin/main", base, cwd=checkout)
            _git("config", "core.sparseCheckout", "true", cwd=checkout)
            (gd / "info").mkdir(exist_ok=True)
            (gd / "info/sparse-checkout").write_text("!/*\n")
            _git("read-tree", "-mu", "HEAD", cwd=checkout)
            ancestor = _git("merge-base", "origin/main", "HEAD", cwd=checkout)[0].decode().strip()
            if not _git(
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--name-only",
                ancestor,
                "HEAD",
                cwd=checkout,
                limit=2048,
            )[0]:
                raise ReviewError("The local review gate has no changes against the pinned base.")
            if _git("status", "--porcelain", cwd=checkout, limit=2048)[0]:
                raise ReviewError("The private gate worktree is not clean at the pinned revision.")
            env = {
                "HOME": str(home),
                "PATH": SAFE_PATH,
                "LC_ALL": "C",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_COUNT": "2",
                "GIT_CONFIG_KEY_0": "core.hooksPath",
                "GIT_CONFIG_VALUE_0": "/dev/null",
                "GIT_CONFIG_KEY_1": "core.fsmonitor",
                "GIT_CONFIG_VALUE_1": "false",
            }
            call = subprocess.run(
                ["/bin/bash", str(hook), *(["--mark"] if mark else [])],
                input=json.dumps({"cwd": str(checkout)}),
                cwd=checkout,
                env=env,
                capture_output=True,
                text=True,
                check=True,
                timeout=25,
            )
            top = _git("rev-parse", "--show-toplevel", cwd=checkout)[0].rstrip(b"\n")
            key = hashlib.sha256(top).hexdigest()[:16]
            revision = hashlib.sha256((head + "\n").encode()).hexdigest()[:16]
            reviewed = (home / ".claude/review-gate" / key / (revision + ".reviewed")).is_file()
            if reviewed:
                return {
                    **result,
                    "status": "marked" if mark else "passed",
                    "message": call.stdout.strip() or "Reviewed state verified.",
                }
            reply = json.loads(call.stdout or "{}")
            if reply.get("decision") == "block":
                return {
                    **result,
                    "status": "blocked",
                    "message": reply.get("reason", "Local review gate requested review."),
                }
            return {
                **result,
                "message": reply.get("systemMessage", "The local gate did not verify this revision."),
            }
    except (OSError, ValueError, subprocess.SubprocessError, ReviewError) as exc:
        return {
            **result,
            "message": str(exc)
            if isinstance(exc, ReviewError)
            else "Could not verify the installed local review gate.",
        }
