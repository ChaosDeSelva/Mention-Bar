import fcntl
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Resources"))
import mentionbar_artifact_queue as queue


class ArtifactError(Exception):
    pass


class ClaudeUnavailable(ArtifactError):
    pass


URL1 = "https://github.com/owner/repo/pull/1"
URL2 = "https://github.com/owner/repo/pull/2"
A, B, C = "a" * 40, "b" * 40, "c" * 40


class QueueTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.now = 100_000
        self.service = Mock(ArtifactError=ArtifactError, ClaudeUnavailable=ClaudeUnavailable)
        self.revisions = {URL1: {"head": A, "base": B}, URL2: {"head": B, "base": C}}
        self.service.resolve_revisions.return_value = self.revisions
        self.saved = []
        self.service.list_artifacts.return_value = {"artifacts": self.saved}
        self.service.get_artifact.side_effect = self.generate
        self.rows([self.pr(URL1), self.pr(URL2)])

    def pr(self, url, date=10):
        return {"source": "github", "url": url, "date": date}

    def rows(self, rows):
        (self.root / "inbox.json").write_text(json.dumps({"rows": rows}))

    def generate(self, url, *, root, expected_revision):
        self.assertEqual(root, self.root)
        head, base = expected_revision
        self.saved.append({"formatVersion": 2, "url": url, "head": head, "base": base})

    def sync(self):
        return queue.sync(self.root, service=self.service, now=lambda: self.now)

    def test_backfills_merged_and_old_alerts_once_in_recency_order(self):
        self.rows([dict(self.pr(URL1, 2), activity={"context": "Merged", "isComplete": True}),
                   self.pr(URL2, 8), self.pr(URL2.replace("owner", "OWNER"), 4),
                   self.pr(URL2.replace("/pull/", "/issues/")), self.pr("https://example.com/owner/repo/pull/1"),
                   self.pr("https://github.com/owner/../pull/1"), {"source": "email", "url": URL1}])
        self.assertEqual(self.sync()["generated"], 2)
        self.assertEqual([entry["url"] for entry in self.saved], [URL2, URL1])
        self.assertEqual(self.sync()["cached"], 2)
        self.assertEqual(self.service.get_artifact.call_count, 2)

    def test_base_or_head_change_gets_new_artifact(self):
        self.assertEqual(self.sync()["generated"], 2)
        self.revisions[URL1]["base"] = C
        self.assertEqual(self.sync()["generated"], 1)
        self.revisions[URL1]["head"] = B
        self.assertEqual(self.sync()["generated"], 1)

    def test_rebuilds_plain_overview_even_when_revision_matches(self):
        self.saved.append({"formatVersion": 1, "url": URL1, "head": A, "base": B})
        self.assertEqual(self.sync()["generated"], 2)
        self.assertEqual(self.sync()["cached"], 2)

    def test_one_failed_pr_does_not_block_others_or_an_updated_revision(self):
        def one_bad(url, **kwargs):
            if url == URL1:
                raise ArtifactError("PR changed")
            self.generate(url, **kwargs)
        self.service.get_artifact.side_effect = one_bad
        first = self.sync()
        self.assertEqual((first["generated"], first["failed"]), (1, 1))
        self.assertEqual(self.sync()["deferred"], 1)
        self.service.get_artifact.side_effect = self.generate
        self.revisions[URL1]["head"] = C
        self.assertEqual(self.sync()["generated"], 1)

    def test_claude_signin_or_quota_failure_pauses_other_model_calls_across_runs(self):
        self.service.get_artifact.side_effect = ClaudeUnavailable("Claude login required")
        first = self.sync()
        self.assertEqual((first["failed"], first["deferred"]), (1, 1))
        self.assertEqual(self.sync()["deferred"], 2)
        self.assertEqual(self.service.get_artifact.call_count, 1)
        self.now += 901
        self.service.get_artifact.side_effect = self.generate
        self.assertEqual(self.sync()["generated"], 2)

    def test_inaccessible_or_missing_targets_do_not_trigger_claude(self):
        del self.revisions[URL2]
        result = self.sync()
        self.assertEqual((result["generated"], result["unavailable"]), (1, 1))
        self.assertEqual(self.service.get_artifact.call_count, 1)

    def test_concurrent_sync_never_starts_a_second_generator(self):
        folder = self.root / "private-artifacts"
        folder.mkdir()
        with (folder / "queue.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertTrue(self.sync()["busy"])
        self.service.resolve_revisions.assert_not_called()
        self.assertEqual(self.sync()["generated"], 2)

    def test_github_outage_persists_backoff_but_empty_inbox_needs_no_lookup(self):
        self.service.resolve_revisions.side_effect = ArtifactError("GitHub offline")
        self.assertEqual(self.sync()["failed"], 2)
        self.assertEqual(self.sync()["deferred"], 2)
        self.assertEqual(self.service.resolve_revisions.call_count, 1)
        self.rows([])
        self.now += 901
        self.assertEqual(self.sync()["total"], 0)
        self.assertEqual(self.service.resolve_revisions.call_count, 1)


if __name__ == "__main__":
    unittest.main()
