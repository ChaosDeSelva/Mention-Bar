import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Resources"))
import mentionbar_review_checks as checks
import mentionbar_review_stop as stop
from mentionbar_herdr_worker import worker_session_id


class CheckTests(unittest.TestCase):
    def test_build_can_check_libraries_without_writing_into_source(self):
        scratch = Path("/scratch")
        packages = ["./internal/searchindexer", "./internal/store"]
        self.assertEqual(checks._build_command("go", packages, scratch), ["go", "build", "-p=4", *packages])
        self.assertEqual(
            checks._build_command("go", packages[:1], scratch),
            ["go", "build", "-p=4", "-o", str(scratch / "build-output/package"), packages[0]],
        )

    def test_changed_package_carries_local_replacement_module(self):
        paths = ["src/service/go.mod", "src/service/internal/index/index.go", "src/common/go.mod"]

        def git(repo, *args):
            if args[0] == "ls-tree":
                return "\x00".join(paths).encode()
            if args[-1].endswith("src/service/go.mod"):
                return b"replace org/common => ../common\n"
            return b"module org/common\n"

        with patch.object(checks, "_git", side_effect=git):
            packages, modules, _ = checks._scope(
                ".", "b" * 40, ["src/service/internal/index/deleted.go", "../outside/file.go"]
            )
        self.assertEqual(packages, {"src/service": {"./internal/index"}})
        self.assertEqual(modules, ["src/common", "src/service"])

    def test_unsupported_or_missing_revision_never_claims_a_local_pass(self):
        self.assertEqual(checks.local_checks({}, ".", [])["checks"][0]["status"], "unavailable")
        with patch.object(checks, "_scope", return_value=({}, [], [])):
            result = checks.local_checks({"head_sha": "a" * 40}, ".", ["UI.swift"])
        self.assertEqual(result["checks"][0]["status"], "unavailable")

    def test_only_base_lint_command_selects_module_relative_changed_go_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "repo"
            work.mkdir()

            def git(*args):
                return checks._git(work, *args).decode().strip()

            git("init", "--template=")
            git("config", "user.name", "Fixture")
            git("config", "user.email", "fixture@example.invalid")
            policy = work / ".moon/tasks/go.yml"
            policy.parent.mkdir(parents=True)
            policy.write_text("# command: golangci-lint run --new-from-merge-base=origin/main\n")
            for name in ("src/mod/pkg/a.go", "src/other/b.go", "src/mod/NOTES.md"):
                path = work / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("before\n")
            git("add", ".")
            git("commit", "-qm", "initial")
            initial = git("rev-parse", "HEAD")
            policy.write_text("  lint:\n    command: 'golangci-lint run --new-from-merge-base=origin/main'\n")
            git("commit", "-qam", "configure lint")
            base = git("rev-parse", "HEAD")
            for name in ("src/mod/pkg/a.go", "src/other/b.go", "src/mod/NOTES.md"):
                (work / name).write_text("after\n")
            git("commit", "-qam", "change")
            head = git("rev-parse", "HEAD")
            self.assertEqual(checks._lint_flags(work, initial, head, "src/mod", root), [])
            flags = checks._lint_flags(work, base, head, "src/mod", root)
            self.assertEqual(flags[0], "--new-from-patch")
            patch_text = Path(flags[1]).read_text()
            self.assertIn("+++ b/pkg/a.go", patch_text)
            self.assertNotIn("other/b.go", patch_text)
            self.assertNotIn("NOTES.md", patch_text)

    def test_source_and_control_paths_stay_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp).resolve()
            profile = checks._profile(scratch, [], scratch / "modules")
            writes = [line for line in profile.splitlines() if line.startswith("(allow file-write*")]
            self.assertTrue(any(str(scratch / "build-output") in line for line in writes))
            for protected in (scratch, scratch / "source", scratch / "docker-client"):
                self.assertFalse(any(json.dumps(str(protected)) + ")" in line for line in writes))

    def test_readonly_source_snapshot_includes_cross_project_fixtures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, tree = root / "repo", root / "snapshot"
            repo.mkdir()
            tree.mkdir()
            checks._git(repo, "init", "--template=")
            for name in ("service/go.mod", "webapp/reference.ts"):
                path = repo / name
                path.parent.mkdir()
                path.write_text(name)
            checks._git(repo, "add", ".")
            checks._git(
                repo,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "-qm",
                "fixture",
            )
            head = checks._git(repo, "rev-parse", "HEAD").decode().strip()
            checks._extract(repo, head, ["service"], [], tree, root)
            self.assertEqual((tree / "webapp/reference.ts").read_text(), "webapp/reference.ts")

    def test_oversized_scope_is_rejected_before_creating_an_archive(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(checks, "_git") as git:
            root = Path(tmp)
            git.return_value = b"100644 blob 0123456789 600000000\tbig.bin\x00"
            with self.assertRaisesRegex(ValueError, "size limit"):
                checks._extract(root, "a" * 40, ["service"], [], root / "tree", root)
            self.assertTrue(all(call.args[1] == "ls-tree" for call in git.call_args_list))

    def run_isolated_fixture(self, execute, *, symlink=False):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        scratch = Path(temp.name).resolve()
        tree = scratch / "source"
        (tree / "service/pkg").mkdir(parents=True)
        (scratch / "build-output").mkdir()
        cli = ["docker", "--host", "unix:///fixture/engine.sock"]
        env = {"HOME": str(scratch / "docker-client"), "DOCKER_CONFIG": str(scratch / "docker-client")}

        def compile(name, args, cwd, profile, environment, parent):
            self.assertEqual(
                (environment["GOOS"], environment["GOARCH"], environment["CGO_ENABLED"]),
                ("linux", "arm64", "0"),
            )
            out = Path(args[args.index("-o") + 1])
            if symlink:
                out.symlink_to(Path(__file__).resolve())
            else:
                out.write_bytes(b"test")
            return {"status": "passed"}

        with (
            patch.object(checks, "_docker_client", return_value=(cli, env)),
            patch.object(checks, "_run", side_effect=compile),
            patch.object(checks, "_execute", execute),
            patch.object(checks.subprocess, "run") as docker,
        ):
            docker.return_value.stdout = "sha256:" + "a" * 64 + " arm64"
            docker.return_value.returncode = 0
            docker.return_value.stderr = b""
            result = checks._isolated_tests(
                Path("/trusted/go"), ["./pkg"], "service", "profile", {}, scratch, tree
            )
        return result[0], docker, scratch, tree

    def test_linux_fallback_only_mounts_verified_readonly_inputs_and_retains_failure(self):
        run = Mock(return_value=(1, "--- FAIL: TestExpected\n    package_test.go:15: missing prerequisite\n"))
        result, docker, scratch, tree = self.run_isolated_fixture(run)
        self.assertEqual(result["status"], "failed")
        self.assertIn("TestExpected", result["detail"])
        self.assertIn("missing prerequisite", result["detail"])
        args, _, env = run.call_args.args
        for flag in (
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pull=never",
        ):
            self.assertIn(flag, args)
        mounts = [args[i + 1] for i, v in enumerate(args) if v == "--mount"]
        self.assertEqual(len(mounts), 2)
        self.assertIn(f"type=bind,source={tree},target=/source,readonly", mounts)
        self.assertTrue(all(m.endswith(",readonly") and "sock" not in m for m in mounts))
        self.assertNotIn("build-output", mounts[-1])
        self.assertEqual(args[args.index("--workdir") + 1], "/source/service/pkg")
        self.assertEqual(args[args.index("--user") + 1], f"{os.getuid()}:{os.getgid()}")
        self.assertEqual(env["HOME"], str(scratch / "docker-client"))
        name = args[args.index("--name") + 1]
        self.assertEqual(docker.call_args.args[0][-3:], ["rm", "-f", name])

    def test_linux_fallback_cleans_only_its_own_container_after_timeout(self):
        run = Mock(side_effect=subprocess.TimeoutExpired("docker", checks.TIMEOUT))
        result, docker, _, _ = self.run_isolated_fixture(run)
        self.assertEqual(result["status"], "timeout")
        args = run.call_args.args[0]
        self.assertEqual(docker.call_args.args[0][-3:], ["rm", "-f", args[args.index("--name") + 1]])

    def test_symlink_in_place_of_compiler_output_prevents_docker_execution(self):
        run = Mock()
        result, docker, _, _ = self.run_isolated_fixture(run, symlink=True)
        self.assertEqual(result["status"], "unavailable")
        run.assert_not_called()
        self.assertEqual(docker.call_count, 1)

    def test_stop_hook_follows_only_its_own_verified_conversation(self):
        rid = "c" * 64
        job = Mock(return_value=(1, "launched", None, {"id": rid}))
        gate = Mock(return_value={"status": "passed"})
        status = Mock(return_value={"state": "running"})
        self.assertEqual(stop.stop(rid, {"session_id": "other"}, job=job, gate=gate, status=status), {})
        job.assert_not_called()
        event = {"session_id": worker_session_id(rid)}
        self.assertEqual(stop.stop(rid, event, job=job, gate=gate, status=status)["decision"], "block")
        gate.assert_not_called()
        status.return_value = {"state": "complete"}
        self.assertEqual(stop.stop(rid, event, job=job, gate=gate, status=status), {})
        gate.assert_called_once_with({"id": rid})
        status.return_value = {"state": "failed"}
        self.assertIn("incomplete", stop.stop(rid, event, job=job, gate=gate, status=status)["systemMessage"])


if __name__ == "__main__":
    unittest.main()
