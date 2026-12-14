import copy
import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Resources"))
import mentionbar_artifacts as artifacts
import mentionbar_review_panel as panel
import mentionbar_review_source as source
from test_mentionbar_artifacts import DOC


class ReviewSourcesForExplainers(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.url = "https://github.com/owner/repo/pull/2"
        self.head, self.base = "a" * 40, "b" * 40
        item = dict(id="1" * 64, repository="owner/repo", number=2, url=self.url,
                    viewer="me", head_sha=self.head, base_sha=self.base)
        with sqlite3.connect(self.root / "review-listener.sqlite3") as db:
            db.execute("CREATE TABLE event_targets (id TEXT PRIMARY KEY, target TEXT NOT NULL)")
            db.execute("INSERT INTO event_targets VALUES(?, ?)", (item["id"], json.dumps(item)))
        _, path, _, _ = panel._paths(item, self.root)
        checked = [
            {"path": "unchanged.go", "line": 4, "quote": "return saved", "reason": "private opinion"},
            {"path": "wrong.go", "line": 1, "quote": "return saved"},
        ]
        report = dict(panel._identity(item), version=2, evidence_paths=["unchanged.go"],
                      adjudication={}, public_feedback="",
                      passes=[dict(dimension=seat, grade="C-", checked=checked, findings=[])
                              for seat in panel.SEATS])
        artifacts._atomic(path, report)
        repo_hash = hashlib.sha256(b"owner/repo").hexdigest()
        self.repo = self.root / "review-sources" / repo_hash / "objects.git"
        self.repo.mkdir(parents=True)

    def test_match_rechecks_exact_line_at_pinned_head_and_keeps_only_source(self):
        lines = ["package test", "", "func result() {", "return saved", "}"]
        with patch.object(source, "_source_lines", return_value=lines) as read:
            evidence = artifacts.technical.read_review_snippets(self.root, self.url, self.head, self.base)
        self.assertEqual(evidence, [{"file": "unchanged.go", "start": 1, "source": "\n".join(lines)}])
        self.assertEqual({c.args[:2] for c in read.call_args_list}, {(self.repo, self.head)})
        doc = copy.deepcopy(DOC)
        doc["technical"]["details"][0]["files"] = ["unchanged.go"]
        data = {"files": [], "source_excerpts": evidence}
        with patch.object(artifacts, "subscription_json", return_value=doc):
            self.assertEqual(artifacts._generate(data, self.root, 1), doc)
            doc["technical"]["details"][0]["files"] = ["wrong.go"]
            with self.assertRaises(artifacts.ArtifactError):
                artifacts._generate(data, self.root, 1)

    def test_other_pr_head_or_base_never_adds_evidence(self):
        with patch.object(panel, "panel_status", side_effect=AssertionError("unrelated panel")):
            for url, head, base in [(self.url + "0", self.head, self.base),
                                    (self.url, "c" * 40, self.base),
                                    (self.url, self.head, "d" * 40)]:
                with self.subTest(url=url, head=head, base=base):
                    self.assertEqual(artifacts.technical.read_review_snippets(self.root, url, head, base), [])
