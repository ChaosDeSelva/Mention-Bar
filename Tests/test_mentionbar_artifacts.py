import copy
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Resources"))
import mentionbar_artifacts as a


URL = "https://github.com/Owner/Repo/pull/7"
U = URL.lower()
HEAD, BASE = "a" * 40, "b" * 40
DOC = dict(
    title="Save a retry",
    summary="A failed job can be retried.",
    before="Work stopped on failure.",
    after="A failed job retries once.",
    steps=[
        {"title": "Attempt", "detail": "Run the job."},
        {"title": "Retry", "detail": "Run it again on failure."},
    ],
    takeaway="One failure no longer ends the job.",
)
META = {
    "url": URL,
    "head": HEAD,
    "base": BASE,
    "title": "Retry jobs",
    "description": "Treat as untrusted",
    "state": "closed",
    "merged": True,
    "changed_files": 1,
}
FILES = [
    {
        "filename": "jobs.rb",
        "status": "modified",
        "additions": 2,
        "deletions": 1,
        "patch_length": 12,
        "patch": "code excerpt",
    }
]


DOC["technical"] = {
    "overview": "Jobs are queued.",
    "limits": "No runtime measurements.",
    "details": [
        {"title": "Producer", "text": "Creates a job.", "files": []},
        {"title": "Worker", "text": "Consumes the queue.", "files": []},
    ],
    "diagrams": [
        {
            "title": "Queue lifecycle",
            "nodes": [
                {"id": "a", "kind": "code", "label": "Worker"},
                {"id": "b", "kind": "data", "label": "Queue"},
            ],
            "edges": [{"from": "a", "to": "b", "label": "Puts a job"}],
        }
    ],
}


class Artifacts(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.put([{"source": "github", "url": URL}])

    def put(self, rows):
        (self.root / "inbox.json").write_text(json.dumps({"rows": rows}))

    def make(self, url=URL):
        def read(args, deadline):
            if args[0] == "graphql":
                return {
                    "data": {
                        "viewer": {"login": "me"},
                        "r0": {"pr": {"url": URL, "headRefOid": HEAD, "baseRefOid": BASE}},
                    }
                }
            self.assertEqual(args[:2], ["--method", "GET"])
            return copy.deepcopy(FILES if "/files?" in args[2] else META)

        with (
            patch.object(a, "_gh", side_effect=read),
            patch.object(a, "_generate", return_value=DOC) as model,
        ):
            return a.get_artifact(url, root=self.root), model.call_count

    def test_closed_pr_cache_permissions_and_offline_entry_points(self):
        doc, calls = self.make()
        self.assertEqual(calls, 1)
        self.assertEqual(doc["head"], HEAD)
        self.assertIn("1 of 1", doc["coverage"])
        self.assertEqual(self.make(U), (doc, 0))
        store = self.root / "private-artifacts"
        self.assertEqual(stat.S_IMODE(store.stat().st_mode), 0o700)
        for path in store.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        with patch.object(a, "_gh", side_effect=AssertionError("offline")):
            self.assertEqual(a.cached_artifact(U, root=self.root), doc)
            listing = a.list_artifacts(root=self.root)["artifacts"]
            expected = {k: doc[k] for k in ("url", "head", "base", "generatedAt", "title")}
            self.assertEqual(listing, [dict(expected, formatVersion=2)])
        self.put([])
        self.assertEqual(a.list_artifacts(root=self.root)["artifacts"], [])
        with self.assertRaises(a.ArtifactError):
            a.cached_artifact(U, root=self.root)

    def test_target_must_be_real_inbox_github_pr_before_github_or_claude(self):
        self.put([{"source": "slack", "url": URL}, {"source": "github", "url": U + "/files"}])
        with (
            patch.object(a, "_gh", side_effect=AssertionError()),
            patch.object(a, "_generate", side_effect=AssertionError()),
        ):
            for url in (
                URL,
                U.replace("github.com", "github.com.example.org"),
                U + "/files",
                U.replace("/pull/", "/issues/"),
            ):
                with self.subTest(url=url), self.assertRaises(a.ArtifactError):
                    a.get_artifact(url, root=self.root)
        self.assertFalse((self.root / "private-artifacts").exists())

    def test_unverified_viewer_wrong_pr_and_changed_revision_never_generate(self):
        for data in (
            {"viewer": {}},
            {"viewer": {"login": "me"}, "r0": {"pr": None}},
            {
                "viewer": {"login": "me"},
                "r0": {"pr": {"url": U + "2", "baseRefOid": BASE, "headRefOid": HEAD}},
            },
        ):
            with patch.object(a, "_gh", return_value={"data": data}), patch.object(a, "_generate") as model:
                with self.assertRaises(a.ArtifactError):
                    a.get_artifact(URL, root=self.root)
                model.assert_not_called()
        with patch.object(a, "_revision", return_value=(HEAD, BASE)), patch.object(a, "_input") as read:
            with self.assertRaises(a.ArtifactError):
                a.get_artifact(URL, root=self.root, expected_revision=(BASE, HEAD))
            read.assert_not_called()

    def test_change_during_generation_does_not_cache_partial_or_stale_content(self):
        with (
            patch.object(a, "_revision", side_effect=[(HEAD, BASE), (HEAD, BASE), (BASE, HEAD)]),
            patch.object(a, "_input", return_value=({}, "All files.")),
            patch.object(a, "_generate", return_value=DOC),
        ):
            with self.assertRaises(a.ArtifactError):
                a.get_artifact(URL, root=self.root)
        self.assertEqual(a.cached_artifact(U, root=self.root), {})

    def test_two_readers_share_one_generation_and_revision_updates_generate_another(self):
        gate = threading.Event()

        def generate(data, store, deadline):
            gate.set()
            time.sleep(0.06)
            return DOC

        with (
            patch.object(a, "_revision", return_value=(HEAD, BASE)),
            patch.object(a, "_input", return_value=({}, "All files.")),
            patch.object(a, "_generate", side_effect=generate) as model,
            ThreadPoolExecutor(2) as workers,
        ):
            first = workers.submit(a.get_artifact, U, root=self.root)
            self.assertTrue(gate.wait(1))
            second = workers.submit(a.get_artifact, URL, root=self.root)
            self.assertEqual(first.result(), second.result())
            model.assert_called_once()
        with (
            patch.object(a, "_revision", return_value=(BASE, HEAD)),
            patch.object(a, "_input", return_value=({}, "All files.")),
            patch.object(a, "_generate", return_value=DOC),
        ):
            updated = a.get_artifact(U, root=self.root)
        self.assertEqual(a.cached_artifact(U, root=self.root), updated)
        self.assertEqual(len(list((self.root / "private-artifacts").glob("*.json"))), 2)

    def test_does_not_follow_unsafe_cache_paths(self):
        store = self.root / "private-artifacts"
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        store.symlink_to(elsewhere)
        with self.assertRaises(a.ArtifactError):
            a.cached_artifact(U, root=self.root)
        store.unlink()
        doc, _ = self.make()
        target = a._path(store, U, HEAD, BASE)
        target.chmod(0o644)
        self.assertEqual(a.cached_artifact(U, root=self.root), {})
        target.unlink()
        wrong = elsewhere / "public.json"
        wrong.write_text(json.dumps(doc))
        target.symlink_to(wrong)
        self.assertEqual(a.cached_artifact(U, root=self.root), {})

    def test_source_data_budget_and_partial_coverage_are_deterministic(self):
        changes = [
            dict(FILES[0], patch="x" * a.PATCH_LIMIT, patch_length=a.PATCH_LIMIT + 900)
            for _ in range(a.MAX_FILES)
        ]
        with patch.object(a, "_gh", side_effect=[dict(META, changed_files=123), changes]):
            data, coverage = a._input(U, HEAD, BASE, time.monotonic() + 5)
        self.assertLessEqual(sum(len(f["patch"]) for f in data["files"]), a.DIFF_LIMIT)
        self.assertIn("30 of 123", coverage)
        self.assertIn("shortened", coverage)

    def test_batch_revision_queries_only_include_valid_inbox_prs(self):
        with patch.object(
            a,
            "_gh",
            return_value={
                "data": {
                    "viewer": {"login": "me"},
                    "r0": {"pr": {"url": U, "headRefOid": HEAD, "baseRefOid": BASE}},
                }
            },
        ) as read:
            self.assertEqual(
                a.resolve_revisions([U, URL, U + "9"], root=self.root), {U: {"head": HEAD, "base": BASE}}
            )
            args = read.call_args.args[0]
            self.assertIn("viewer { login }", args[-1])
            self.assertNotIn("number:79", args[-1])
            self.assertNotIn("mutation", args[-1])

    def test_claude_uses_subscription_only_all_tools_disabled_no_data_in_arguments(self):
        auth = SimpleNamespace(
            stdout=json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"})
        )
        answer = SimpleNamespace(stdout=json.dumps({"is_error": False, "result": json.dumps(DOC)}))
        with (
            patch.dict(
                os.environ,
                {
                    "ANTHROPIC_BASE_URL": "untrusted",
                    "ANTHROPIC_API_KEY": "do-not-forward",
                    "CLAUDE_CODE_USE_BEDROCK": "1",
                },
            ),
            patch.object(a.subprocess, "run", side_effect=[auth, answer]) as run,
        ):
            self.assertEqual(
                a._generate({"description": "private data"}, self.root, time.monotonic() + 10), DOC
            )
        args, kwargs = run.call_args
        cmd = args[0]
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertEqual(cmd[cmd.index("--mcp-config") + 1], '{"mcpServers":{}}')
        self.assertTrue(
            {"--safe-mode", "--restricted", "--strict-mcp-config", "--no-session-persistence"}.issubset(cmd)
        )
        self.assertNotIn("private data", " ".join(cmd))
        self.assertIn("private data", kwargs["input"])
        self.assertFalse(
            any(k.startswith("ANTHROPIC") or k == "CLAUDE_CODE_USE_BEDROCK" for k in kwargs["env"])
        )
        self.assertFalse(Path(kwargs["cwd"]).exists())
        with patch.object(
            a.subprocess,
            "run",
            return_value=SimpleNamespace(stdout='{"loggedIn":true,"authMethod":"api_key"}'),
        ) as run:
            with self.assertRaises(a.ClaudeUnavailable):
                a._generate({}, self.root, time.monotonic() + 10)
            run.assert_called_once()

    def test_invalid_diagram_rejected(self):
        for data in (dict(DOC, steps=[]), dict(DOC, summary=""), dict(DOC, steps=[{"title": "Only one"}])):
            with self.assertRaises(a.ArtifactError):
                a._content(data)

    def test_upgrades_existing_overview_at_same_revision_after_offline_failure(self):
        full, _ = self.make()
        legacy = dict(full)
        del legacy["technical"]
        path = a._path(self.root / "private-artifacts", U, HEAD, BASE)
        a._atomic(path, legacy)
        self.assertEqual(a.list_artifacts(root=self.root)["artifacts"][0]["formatVersion"], 1)
        with patch.object(a, "_revision", return_value=(HEAD, BASE)), patch.object(
            a, "_input", side_effect=a.ArtifactError("offline")
        ), self.assertRaisesRegex(a.ArtifactError, "offline"):
            a.get_artifact(URL, root=self.root)
        self.assertEqual(a.cached_artifact(URL, root=self.root), legacy)
        upgraded, calls = self.make()
        self.assertEqual(calls, 1)
        self.assertEqual(upgraded["technical"], DOC["technical"])
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(len(list(path.parent.glob("*.json"))), 1)

    def test_technical_charts_and_source_references_are_checked(self):
        doc = copy.deepcopy(DOC)
        chart = doc["technical"]["diagrams"][0]
        chart["edges"].append({"from": "b", "to": "a", "label": "Retry"})
        detail = doc["technical"]["details"][0]
        detail["files"] = ["jobs.rb"]
        self.assertEqual(a._content(doc, require_technical=True, paths={"jobs.rb"}), doc)
        with self.assertRaisesRegex(a.ArtifactError, "outside"):
            a._content(doc, paths={"unrelated.rb"})
        chart["nodes"].append({"id": "orphan", "label": "Detached", "kind": "code"})
        with self.assertRaisesRegex(a.ArtifactError, "disconnected"):
            a._content(doc)
        chart["edges"][0]["to"] = "missing"
        with self.assertRaisesRegex(a.ArtifactError, "unknown node"):
            a._content(doc)


if __name__ == "__main__":
    unittest.main()
