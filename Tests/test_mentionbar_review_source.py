import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Resources"))
import mentionbar_review_source as src


class SourceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.work = self.home / "Code" / "sample-project"
        self.work.mkdir(parents=True)
        src._git("init", "--template=", self.work)
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("remote", "add", "origin", "git@github.com:owner/repo.git")
        (self.work / "main.go").write_text("package example\nconst Value = 10\n")
        (self.work / "caller.go").write_text("package example\nconst KeptValue = Value\n")
        (self.work / "caller_test.go").write_text(
            "package example\n"
            + "\n" * 310
            + 'func TestValueIsKept(t *testing.T) {\n    if KeptValue == 0 { t.Fatal("missing value") }\n}\n'
        )
        (self.work / "link").symlink_to(self.home)
        self.git("add", ".")
        self.git("commit", "-qm", "fixture base")
        self.base = self.git("rev-parse", "HEAD").strip()
        (self.work / "main.go").write_text("package example\nconst Value = 21\n")
        self.git("add", ".")
        self.git("commit", "-qm", "fixture change")
        self.head = self.git("rev-parse", "HEAD").strip()
        self.item = {
            "id": "e" * 64,
            "head_sha": self.head,
            "base_sha": self.base,
            "repository": "owner/repo",
            "number": 7,
            "url": "https://github.com/owner/repo/pull/7",
            "viewer": "Fixture",
        }
        self.root = self.home / "app-support"
        self.patches = [
            patch.object(Path, "home", return_value=self.home),
            patch.object(src, "_live", return_value={"title": "title", "body": "full description"}),
            patch.object(src, "_discussion", return_value={"complete": True, "items": []}),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def git(self, *args):
        return src._git(*args, cwd=self.work)[0].decode()

    def test_verified_origin_and_pins_ignore_local_worktree_and_unrelated_clone(self):
        self.assertIsNone(src._local_objects("other/repo", self.home / "Code"))
        self.assertEqual(
            src._local_objects("OwNeR/RePo", self.home / "Code"), (self.work / ".git/objects").resolve()
        )
        (self.work / "main.go").write_text("local unsaved edits\n")
        repo = src.prepare(self.item, root=self.root)
        self.assertNotEqual(repo, self.work / ".git")
        self.assertEqual(src._read(repo, self.head, "main.go", 2, 1)["content"], "const Value = 21")
        self.assertEqual(src._read(repo, self.base, "main.go", 2, 1)["content"], "const Value = 10")
        self.assertEqual(src._search(repo, self.head, "KeptValue", "")["matches"][0]["path"], "caller.go")
        self.assertEqual((self.work / "main.go").read_text(), "local unsaved edits\n")

    def test_symlinks_traversal_wrong_commit_and_untrusted_url_cannot_read(self):
        repo = src.prepare(self.item, root=self.root)
        for path in ["link", "../main.go", "/etc/passwd", "main.go\n"]:
            with self.assertRaises(src.ReviewError):
                src._read(repo, self.head, path, 1, 1)
        for item in [
            dict(self.item, url="https://localhost/pull/7"),
            dict(self.item, head_sha="HEAD"),
            dict(self.item, repository="other/repo"),
            dict(self.item, number=8),
        ]:
            with self.assertRaises(src.ReviewError):
                src._validate(item)

    def test_context_pack_records_pinned_diff_prose_and_requested_unchanged_source(self):
        ci = {"status": "success", "checks": [], "head": self.head}
        with patch.object(src, "checks", return_value=ci):
            pack = src.context_pack(self.item, root=self.root, evidence_paths=["caller.go"])
        self.assertEqual(pack["head"], self.head)
        self.assertEqual(pack["base"], self.base)
        self.assertEqual(pack["description"], "full description")
        self.assertEqual(pack["ci"], ci)
        self.assertEqual([d["filename"] for d in pack["diff"]], ["main.go"])
        self.assertTrue(pack["complete_diff"])
        self.assertEqual(pack["files"][0]["path"], "caller.go")
        late_test = next(t for t in pack["neighboring_go_tests"] if t["name"] == "TestValueIsKept")
        self.assertGreater(late_test["line"], 280)
        self.assertTrue(
            any(
                b["path"] == "caller_test.go"
                and b["start_line"] == late_test["line"]
                and 't.Fatal("missing value")' in b["content"]
                for b in pack["files"]
            )
        )

    def test_ci_uses_exact_head_and_latest_status_for_each_legacy_context(self):
        checks = [
            {"head": self.head, "name": "build", "status": "completed", "conclusion": "success"},
            {"head": self.base, "name": "wrong SHA", "status": "completed", "conclusion": "failure"},
        ]
        statuses = [
            {"id": 1, "name": "suite", "status": "error", "conclusion": "error"},
            {"id": 2, "name": "suite", "status": "success", "conclusion": "success"},
        ]
        with patch.object(src, "gh_read", side_effect=([checks], [statuses])) as api:
            result = src.checks(self.item)
        self.assertTrue(result["complete"])
        self.assertEqual(result["status"], "success")
        self.assertEqual([c["name"] for c in result["checks"]], ["build", "suite"])
        self.assertTrue(all(self.head in c.args[0][3] for c in api.call_args_list))
        with patch.object(src, "gh_read", side_effect=src.ReviewError("offline")):
            self.assertEqual(src.checks(self.item)["status"], "unavailable")
        with patch.object(src, "gh_read", side_effect=([[]], [[]])):
            self.assertFalse(src.checks(self.item)["complete"])

    def test_local_gate_only_marks_request_private_pinned_worktree(self):
        hook = self.home / ".claude/hooks/review-gate.sh"
        hook.parent.mkdir(parents=True)
        hook.write_text("""#!/bin/bash
set -eu
test -z "$(git status --porcelain)"
test "$(git symbolic-ref --short HEAD)" = mentionbar/review-7
test ! -e caller.go
top=$(git rev-parse --show-toplevel)
dir="$HOME/.claude/review-gate/$(printf '%s' "$top" | shasum -a 256 | cut -c1-16)"
state=$(git rev-parse HEAD | shasum -a 256 | cut -c1-16)
mkdir -p "$dir"
if [ "${1:-}" = "--mark" ]; then touch "$dir/$state.reviewed"
elif [ ! -f "$dir/$state.reviewed" ]; then echo '{"decision":"block","reason":"fixture requires review"}'; fi
""")
        hook.chmod(0o700)
        original_head = self.git("rev-parse", "HEAD")
        self.assertEqual(src.review_gate(self.item, root=self.root)["status"], "blocked")
        self.assertEqual(src.review_gate(self.item, root=self.root, mark=True)["status"], "marked")
        self.assertEqual(src.review_gate(self.item, root=self.root)["status"], "passed")
        separate = dict(self.item, id="9" * 64)
        self.assertEqual(src.review_gate(separate, root=self.root)["status"], "blocked")
        self.assertEqual(self.git("rev-parse", "HEAD"), original_head)
        self.assertFalse((self.home / ".claude/review-gate").exists())
        self.assertTrue((self.work / "caller.go").is_file())


if __name__ == "__main__":
    unittest.main()
