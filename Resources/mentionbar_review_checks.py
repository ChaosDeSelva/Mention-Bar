"""Run revision-pinned Go package checks in an offline, disposable macOS sandbox."""

import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import selectors
import shutil
import signal
import stat
import time
import uuid
import subprocess
import tarfile
import tempfile


GIT = "/usr/bin/git"
SANDBOX = "/usr/bin/sandbox-exec"
SHA = re.compile(r"[a-f0-9]{40}")
TIMEOUT = 150


def _git(repo, *args):
    env = {
        "PATH": "/usr/bin:/bin",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    return subprocess.run(
        [GIT, "-C", str(repo), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=30,
        env=env,
    ).stdout


def _safe(path):
    return (
        isinstance(path, str)
        and not path.startswith(("/", "-"))
        and "\x00" not in path
        and bool(path)
        and all(p not in ("", ".", "..", ".git") for p in path.split("/"))
    )


def _scope(repo, head, files):
    paths = _git(repo, "ls-tree", "-rz", "--name-only", head).decode().split("\0")
    manifests = {str(PurePosixPath(p).parent) for p in paths if p == "go.mod" or p.endswith("/go.mod")}
    go_directories = {PurePosixPath(p).parent for p in paths if p.endswith(".go")}
    packages = {}
    for file in files:
        if not _safe(file) or not file.endswith(".go"):
            continue
        directory = PurePosixPath(file).parent
        if directory not in go_directories:
            continue
        module = next((str(p) for p in [directory, *directory.parents] if str(p) in manifests), None)
        if module is not None:
            rel = str(directory.relative_to(module))
            packages.setdefault(module, set()).add("." if rel == "." else "./" + rel)
    modules, pending = set(packages), list(packages)
    while pending:
        mod = pending.pop()
        path = "go.mod" if mod == "." else mod + "/go.mod"
        content = _git(repo, "show", head + ":" + path).decode()
        for match in re.finditer(r'=>\s+"?(\.{1,2}/[^\s"]+)', content):
            dependency = posixpath.normpath(posixpath.join(mod, match[1]))
            if dependency in manifests and dependency not in modules:
                modules.add(dependency)
                pending.append(dependency)
    configs = [
        p for p in paths if p in (".golangci.yml", ".golangci.yaml", ".golangci.toml", ".golangci.json")
    ]
    return packages, sorted(modules), configs


def _within_archive_budget(repo, head, paths):
    raw = _git(repo, "ls-tree", "-rlz", head, "--", *paths)
    entries = [row.partition(b"\t")[0].split() for row in raw.split(b"\0") if row]
    return len(entries) <= 40_000 and sum(int(e[3]) for e in entries if e[1] == b"blob") <= 512 * 1024**2


def _extract(repo, head, modules, configs, tree, scratch):
    archive = scratch / "source.tar"
    # Monorepo tests may read fixtures in non-Go sibling projects.
    paths = [] if _within_archive_budget(repo, head, []) else modules + configs
    if paths and not _within_archive_budget(repo, head, paths):
        raise ValueError("The selected modules exceed the local verification size limit")
    _git(repo, "archive", "--format=tar", "-o", str(archive), head, "--", *paths)
    total = 0
    links = []
    with tarfile.open(archive) as tar:
        for entry in tar:
            if not _safe(entry.name):
                raise ValueError("Invalid repository path")
            if entry.isdir():
                continue
            if entry.issym():
                target = posixpath.normpath(posixpath.join(posixpath.dirname(entry.name), entry.linkname))
                if not _safe(target):
                    raise ValueError("A package symlink points outside the source tree")
                links.append((tree / entry.name, entry.linkname))
                continue
            if not entry.isfile():
                raise ValueError("The selected packages require a non-regular file")
            total += entry.size
            if total > 512 * 1024**2:
                raise ValueError("The selected modules exceed the local verification size limit")
            destination = tree / entry.name
            destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tar.extractfile(entry) as src, destination.open("xb") as dst:
                shutil.copyfileobj(src, dst)
            destination.chmod(0o700 if entry.mode & 0o100 else 0o600)
    for destination, link in links:
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        destination.symlink_to(link)
    for destination, _ in links:
        try:
            if not destination.resolve().is_relative_to(tree):
                raise ValueError("A package symlink resolves outside the source tree")
        except RuntimeError:
            raise ValueError("A package symlink forms a cycle") from None
    archive.unlink()


def _tool(name, version=None):
    if version and re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,2}", version):
        mise = Path.home() / ".local/share/mise/installs"
        options = (
            [mise / "go" / version / "bin/go"]
            if name == "go"
            else sorted(
                (mise / "aqua-golangci-golangci-lint" / version).glob(
                    "golangci-lint-*-darwin-*/golangci-lint"
                )
            )
        )
        installed = next((p for p in options if p.is_file() and os.access(p, os.X_OK)), None)
        if installed:
            return installed
    locations = [Path("/opt/homebrew/bin"), Path("/usr/local/bin"), Path.home() / "go/bin"]
    return next((p / name for p in locations if os.access(p / name, os.X_OK)), None)


def _profile(scratch, tools, cache):
    def path(value):
        return "(subpath " + json.dumps(str(value)) + ")"

    paths = [
        "/System",
        "/usr",
        "/bin",
        "/sbin",
        "/Library/Developer",
        "/private/etc/paths",
        "/opt/homebrew/Cellar",
        "/opt/homebrew/opt",
        "/opt/homebrew/bin",
        cache,
    ]
    paths.extend(t.resolve().parent.parent if t.name == "go" else t.resolve() for t in tools if t)
    writable = [scratch / name for name in ("home", "tmp", "build-cache", "build-output")]
    return "\n".join(
        [
            "(version 1)",
            "(deny default)",
            '(import "system.sb")',
            "(deny network*)",
            "(allow process-exec process-fork sysctl-read)",
            "(allow signal (target children))",
            "(allow file-read-metadata)",
            "(allow file-read* " + " ".join(path(p) for p in paths) + ")",
            '(allow file-read* (literal "/dev/null") (literal "/dev/urandom") (literal "/dev/random"))',
            '(allow file-write* (literal "/dev/null"))',
            "(allow file-read* " + path(scratch.resolve()) + ")",
            "(allow file-write* " + " ".join(path(p) for p in writable) + ")",
        ]
    )


def _execute(command, cwd, env):
    diagnostic = bytearray()
    failure_context, partial_line = bytearray(), b""
    deadline = time.monotonic() + TIMEOUT
    with subprocess.Popen(
        list(map(str, command)),
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    ) as process:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise subprocess.TimeoutExpired(command, TIMEOUT)
                    block = os.read(process.stdout.fileno(), 65_536)
                    if not block:
                        break
                    diagnostic.extend(block[: 65_536 - len(diagnostic)])
                    if failure_context:
                        failure_context.extend(block[: 2400 - len(failure_context)])
                    else:
                        text = partial_line + block
                        failure = re.search(
                            rb"(?mi)^\s*(?:--- FAIL:|panic:|fatal error:)[^\r\n]{1,450}", text
                        )
                        if failure:
                            failure_context.extend(text[failure.start() : failure.start() + 2400].lstrip())
                        partial_line = text.rsplit(b"\n", 1)[-1][-450:]
            status = process.wait(timeout=max(0.01, deadline - time.monotonic()))
            return status, (failure_context + b"\n" + diagnostic).decode(errors="replace")
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def _run(name, command, cwd, sandbox, env, scratch):
    display = " ".join([Path(command[0]).name, *command[1:]])
    try:
        status, diagnostic = _execute([SANDBOX, "-p", sandbox, *command], cwd, env)
    except subprocess.TimeoutExpired:
        return {
            "name": name,
            "command": display,
            "status": "timeout",
            "detail": "Exceeded the local check deadline.",
        }
    if status == 0:
        verdict, detail = "passed", "Exited successfully."
    elif status < 0 or any(
        s in diagnostic.lower()
        for s in (
            "module lookup disabled",
            "operation not permitted",
            "permission denied",
            "sandbox-exec:",
            "built with",
            "requires go >=",
            "cannot find module",
            "network is unreachable",
        )
    ):
        verdict, detail = (
            "unavailable",
            "The offline sandbox or local dependency cache could not run this check.",
        )
    else:
        verdict, detail = (
            "failed",
            f"Exited with code {status}. Inspect the check before attributing the failure to the PR.",
        )
    if status != 0:
        lines = [" ".join(line.split()) for line in diagnostic.splitlines() if line.strip()]
        matching = [
            line
            for line in lines
            if any(
                word in line.lower()
                for word in (
                    "error",
                    "denied",
                    "not permitted",
                    "cannot",
                    "can't",
                    "panic:",
                    "failed",
                    "lookup disabled",
                    "level=",
                )
            )
        ]
        excerpt = (matching or lines)[:2]
        if excerpt:
            text = " ".join(excerpt).replace(str(Path.home()), "~").replace(str(scratch), "<scratch>")
            detail += " " + "".join(c for c in text if c.isprintable())[:450]
    return {"name": name, "command": display, "status": verdict, "detail": detail}


def _docker_client(scratch):
    docker = _tool("docker")
    sockets = [
        Path.home() / ".orbstack/run/docker.sock",
        Path.home() / ".docker/run/docker.sock",
        Path("/var/run/docker.sock"),
    ]
    socket = next((p for p in sockets if p.exists() and stat.S_ISSOCK(p.stat().st_mode)), None)
    if not docker or not socket:
        return None
    cli = [str(docker), "--host", "unix://" + str(socket)]
    home = scratch / "docker-client"
    home.mkdir(mode=0o700, exist_ok=True)
    return cli, {
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "HOME": str(home),
        "DOCKER_CONFIG": str(home),
    }


def _copy_binary(source, destination):
    directory = os.open(source.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(source.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, "rb") as src:
        size = os.fstat(src.fileno())
        if not stat.S_ISREG(size.st_mode) or not 0 < size.st_size <= 512 * 1024**2:
            raise ValueError("The compiled test binary was not a bounded regular file.")
        with destination.open("xb") as dst:
            remaining = size.st_size
            while remaining:
                block = src.read(min(remaining, 1024**2))
                if not block:
                    raise ValueError("The compiled test binary changed before execution.")
                dst.write(block)
                remaining -= len(block)
    destination.chmod(0o555)


def _isolated_tests(go, targets, module, profile, env, scratch, tree):
    docker = _docker_client(scratch)
    if not docker:
        return []
    cli, runtime_env = docker
    try:
        inspect = subprocess.run(
            [*cli, "image", "inspect", "--format", "{{.Id}} {{.Architecture}}", "alpine:3.22"],
            cwd=scratch,
            env=runtime_env,
            capture_output=True,
            timeout=6,
            check=True,
            text=True,
        )
        image, arch = inspect.stdout.strip().split()
        if not re.fullmatch("sha256:[a-f0-9]{64}", image) or arch not in ("arm64", "amd64"):
            return []
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    results = []
    for pkg in targets:
        token = uuid.uuid4().hex
        compiled_path = scratch / "build-output" / f"{token}.test"
        compiled = _run(
            "Compile isolated tests",
            [go, "test", "-c", "-p=4", "-o", str(compiled_path), pkg],
            tree / module,
            profile,
            {**env, "GOOS": "linux", "GOARCH": arch, "CGO_ENABLED": "0"},
            scratch,
        )
        if compiled["status"] != "passed":
            results.append(compiled)
            continue
        test_file = scratch / f"{token}.test"
        try:
            _copy_binary(compiled_path, test_file)
        except FileNotFoundError:
            continue
        except (ValueError, OSError):
            results.append(
                {
                    "name": "Tests (isolated loopback)",
                    "command": f"go test {pkg} (Linux, private loopback)",
                    "status": "unavailable",
                    "detail": "The isolated test executable could not be verified.",
                }
            )
            continue
        directory = (tree / module / pkg).resolve().relative_to(tree)
        name = "mentionbar-test-" + token
        args = [
            *cli,
            "run",
            "--rm",
            "--name",
            name,
            "--pull=never",
            "--network=none",
            "--read-only",
            "--log-driver=none",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--memory=1g",
            "--cpus=2",
            "--pids-limit=128",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--env",
            "HOME=/tmp",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=128m,mode=1777",
            "--mount",
            f"type=bind,source={tree},target=/source,readonly",
            "--mount",
            f"type=bind,source={test_file},target=/test-binary,readonly",
            "--workdir",
            "/source/" + str(directory),
            "--entrypoint",
            "/test-binary",
            image,
            "-test.timeout=2m",
        ]
        report = {"name": "Tests (isolated loopback)", "command": f"go test {pkg} (Linux, private loopback)"}
        try:
            code, diagnostic = _execute(args, scratch, runtime_env)
            verdict = "passed" if code == 0 else "unavailable" if code in (125, 126, 127) else "failed"
            detail = f"Isolated package runner exited with code {code}."
            if code:
                lines = [" ".join(line.split()) for line in diagnostic.splitlines() if line.strip()]
                failure = next(
                    (line for line in lines if re.search(r"--- FAIL:|panic:|fatal error:", line, re.I)), None
                )
                cause = next(
                    (
                        line
                        for line in lines
                        if line != failure
                        and "non-fatal" not in line.lower()
                        and re.search(
                            r"\.go:\d+:|refused|unavailable|not found|no such|permission denied|error",
                            line,
                            re.I,
                        )
                    ),
                    None,
                )
                excerpt = " ".join(dict.fromkeys(filter(None, [failure, cause]))) or (
                    lines[0] if lines else ""
                )
                detail += " " + "".join(c for c in excerpt if c.isprintable())[:450]
            report.update(status=verdict, detail=detail.strip())
        except subprocess.TimeoutExpired:
            report.update(status="timeout", detail="The isolated package test exceeded its deadline.")
        except OSError:
            report.update(status="unavailable", detail="Could not start the isolated package runner.")
        finally:
            # A disconnected Docker CLI can leave a container alive despite --rm.
            try:
                removed = subprocess.run(
                    [*cli, "rm", "-f", name],
                    env=runtime_env,
                    cwd=scratch,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    timeout=10,
                )
                if removed.returncode and not any(
                    ok in removed.stderr.lower() for ok in (b"no such container", b"already in progress")
                ):
                    report["detail"] += " Container cleanup could not be confirmed."
            except (OSError, subprocess.TimeoutExpired):
                report["detail"] = report.get("detail", "") + " Container cleanup could not be confirmed."
        results.append(report)
    return results


def _lint_flags(repo, base, head, module, scratch):
    if not SHA.fullmatch(base or ""):
        return []
    try:
        policy = _git(repo, "show", base + ":.moon/tasks/go.yml").decode()
    except subprocess.CalledProcessError:
        return []
    # Only a base-branch lint command can opt this check into changed-lines reporting.
    pattern = r"""^\s*command:\s*['"]?golangci-lint\s+run\s+[^#\n]*?--new-from-merge-base(?:=|\s+)origin/main(?=\s|['"]|$)"""
    if not re.search(pattern, policy, re.MULTILINE):
        return []
    relative = [] if module == "." else ["--relative=" + module]
    pathspec = ":(glob)**/*.go" if module == "." else ":(glob)" + module + "/**/*.go"
    patch = scratch / "lint-changes.patch"
    patch.write_bytes(
        _git(repo, "diff", "--no-ext-diff", "--no-textconv", *relative, base + "..." + head, "--", pathspec)
    )
    return ["--new-from-patch", str(patch)]


def _build_command(go, targets, scratch):
    output = ["-o", str(scratch / "build-output" / "package")] if len(targets) == 1 else []
    return [go, "build", "-p=4", *output, *targets]


def local_checks(item, repo_dir, changed_files):
    scope = "Changed Go packages in a temporary checkout of the reviewed head. Network access is disabled."
    result = {"scope": scope, "checks": []}

    def unavailable(detail):
        result["checks"].append(
            {"name": "Local verification", "status": "unavailable", "command": "", "detail": detail}
        )
        return result

    head = item.get("head_sha", "")
    if not SHA.fullmatch(head):
        return unavailable("Missing pinned Git revision.")
    try:
        packages, modules, configs = _scope(repo_dir, head, changed_files)
        if not packages:
            return unavailable(
                "There are no changed Go packages supported by the local runner. Consult the pinned CI results."
            )
        mise = ""
        try:
            mise = _git(repo_dir, "show", head + ":mise.toml").decode()
        except subprocess.CalledProcessError:
            pass
        go_version = re.search(r'^go\s*=\s*"([0-9.]+)"', mise, re.M)
        lint_version = re.search(r'^"aqua:golangci/golangci-lint"\s*=\s*"([0-9.]+)"', mise, re.M)
        go = _tool("go", go_version[1] if go_version else None)
        lint = _tool("golangci-lint", lint_version[1] if lint_version else None)
        if not go or not os.access(SANDBOX, os.X_OK):
            return unavailable("Go or the macOS sandbox is unavailable.")
        cache = Path.home() / "go/pkg/mod"
        with tempfile.TemporaryDirectory(prefix="mentionbar-check-") as directory:
            scratch = Path(directory).resolve()
            tree = scratch / "source"
            tree.mkdir()
            _extract(repo_dir, head, modules, configs, tree, scratch)
            for d in ("home", "tmp", "build-cache", "build-output"):
                (scratch / d).mkdir(mode=0o700)
            profile = _profile(scratch, [go, lint], cache)
            env = {
                "HOME": str(scratch / "home"),
                "TMPDIR": str(scratch / "tmp"),
                "PATH": f"{go.parent}:/usr/bin:/bin",
                "GOMODCACHE": str(cache),
                "GOCACHE": str(scratch / "build-cache"),
                "GOPROXY": "off",
                "GONOSUMDB": "*",
                "GOSUMDB": "off",
                "GOENV": "off",
                "GOTELEMETRY": "off",
                "GOTOOLCHAIN": "local",
                "GOWORK": "off",
                "GOFLAGS": "-mod=readonly",
                "GOMAXPROCS": "4",
            }
            for module, dirs in sorted(packages.items()):
                targets = sorted(dirs)
                lint_flags = (
                    _lint_flags(repo_dir, item.get("base_sha", ""), head, module, scratch) if lint else []
                )
                for name, cmd in [
                    ("Build", _build_command(go, targets, scratch)),
                    ("Vet", [go, "vet", "-p=4", *targets]),
                    ("Tests", [go, "test", "-p=4", "-count=1", "-timeout=2m", *targets]),
                    ("Lint", [lint, "run", "--timeout=2m", *lint_flags, *targets]),
                ]:
                    if cmd[0]:
                        check = _run(name, cmd, tree / module, profile, env, scratch)
                        result["checks"].append(check)
                        if (
                            name == "Tests"
                            and check["status"] == "unavailable"
                            and "failed to listen" in check["detail"]
                        ):
                            result["checks"].extend(
                                _isolated_tests(go, targets, module, profile, env, scratch, tree)
                            )
                    else:
                        result["checks"].append(
                            {
                                "name": name,
                                "status": "unavailable",
                                "command": "golangci-lint run",
                                "detail": "golangci-lint is not installed in a supported tool location.",
                            }
                        )
    except (ValueError, OSError, UnicodeError, tarfile.TarError, subprocess.SubprocessError) as exc:
        return unavailable(
            str(exc)
            if isinstance(exc, ValueError)
            else "Could not materialize the pinned source or start local checks."
        )
    return result
