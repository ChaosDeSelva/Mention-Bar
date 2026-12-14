import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Resources"))
import mentionbar_grade_status as grades


class GradeStatusTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.url = "https://github.com/Example/Tool/pull/42"
        (self.root / "inbox.json").write_text(json.dumps({"rows": [{"source": "github", "url": self.url}]}))
        self.directory = self.root / "review-panels"
        self.directory.mkdir(mode=0o700)
        self.db = self.root / "review-listener.sqlite3"
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("CREATE TABLE event_targets(id TEXT PRIMARY KEY,target TEXT)")
            db.commit()

    def save(self, id_char="c", head_char="a", completed=100, viewer="me"):
        target = {
            "id": id_char * 64,
            "url": self.url,
            "repository": "Example/Tool",
            "number": 42,
            "viewer": viewer,
            "head_sha": head_char * 40,
            "base_sha": "b" * 40,
        }
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("INSERT INTO event_targets VALUES (?,?)", (target["id"], json.dumps(target)))
            db.commit()
        passes = [
            {
                "dimension": dim,
                "grade": "B+" if dim == "Test coverage" else "A-",
                "rationale": "Grading reason.",
                "gaps": [],
                "findings": [],
                "checked": [{"path": "file.go", "line": 8, "reason": "Verified path."}],
            }
            for dim in grades.panel.SEATS
        ]
        coverage = next(p for p in passes if p["dimension"] == "Test coverage")
        coverage.update(gaps=["A possible missing test."], findings=[{"title": "Possible test gap."}])
        report = {
            **grades.panel._identity(target),
            "completed_at": completed,
            "version": 2,
            "passes": passes,
            "adjudication": {
                "Test coverage/1": {
                    "decision": "disproved",
                    "reason": "Existing test covers it.",
                    "evidence": {"path": "file_test.go", "line": 15},
                }
            },
            "local_checks": {
                "checks": [
                    {
                        "name": "Tests",
                        "status": "passed",
                        "command": "go test ./pkg",
                        "detail": "Exited successfully.",
                    }
                ]
            },
            "public_feedback": "",
        }
        key = grades.artifacts._key(target["id"], target["head_sha"], target["base_sha"])
        path = self.directory / (key + ".json")
        grades.artifacts._atomic(path, report)
        grades.artifacts._atomic(path.with_suffix(".state"), {"state": "complete"})
        return target, path

    def test_read_only_summary_and_original_grade_with_final_decision(self):
        target, path = self.save()
        modified = (path.stat().st_mtime_ns, self.directory.stat().st_mtime_ns, self.db.stat().st_mtime_ns)
        with patch.object(grades.panel, "panel_status", side_effect=AssertionError("mutable panel API")):
            (row,) = grades.snapshot(self.root)["reports"]
            self.assertEqual(row["url"], self.url.lower())
            self.assertEqual(row["requestID"], target["id"])
            self.assertEqual(row["passes"][3], {"dimension": "Test coverage", "grade": "B+"})
            full = grades.show(row["requestID"], self.root)
        p = full["passes"][3]
        self.assertEqual(
            (p["grade"], p["rationale"], p["gaps"]), ("B+", "Grading reason.", ["A possible missing test."])
        )
        self.assertEqual(
            p["findings"],
            [
                {
                    "title": "Possible test gap.",
                    "decision": "disproved",
                    "reason": "Existing test covers it.",
                    "evidence": "file_test.go:15",
                }
            ],
        )
        self.assertEqual(full["checks"][0]["status"], "passed")
        self.assertEqual(
            modified, (path.stat().st_mtime_ns, self.directory.stat().st_mtime_ns, self.db.stat().st_mtime_ns)
        )
        self.assertFalse(path.with_suffix(".lock").exists())

    def test_deduplicates_completed_reports_only_for_same_pr_commits_and_viewer(self):
        self.save(completed=10)
        self.save("d", completed=30)
        self.save("e", "e", completed=20)
        self.save("f", completed=40, viewer="another")
        self.assertEqual(
            [r["requestID"] for r in grades.snapshot(self.root)["reports"]], [c * 64 for c in "fde"]
        )

    def test_invalid_stale_or_incomplete_report_is_omitted_without_hiding_another(self):
        invalid, bad = self.save()
        valid, _ = self.save("d", "e", completed=130)
        expected = [valid["id"]]
        for state in ("running", "failed"):
            grades.artifacts._atomic(bad.with_suffix(".state"), {"state": state})
            self.assertEqual([r["requestID"] for r in grades.snapshot(self.root)["reports"]], expected)
        grades.artifacts._atomic(bad.with_suffix(".state"), {"state": "complete"})
        report = json.loads(bad.read_text())
        report["head"] = "0" * 40
        grades.artifacts._atomic(bad, report)
        self.assertEqual([r["requestID"] for r in grades.snapshot(self.root)["reports"]], expected)
        with self.assertRaises(grades.panel.PanelError):
            grades.show(invalid["id"], self.root)
        (self.root / "inbox.json").write_text('{"rows":[]}')
        with self.assertRaises(grades.panel.PanelError):
            grades.show(valid["id"], self.root)

    def test_missing_directory_has_no_filesystem_side_effects(self):
        self.directory.rmdir()
        snapshot = grades.snapshot(self.root)
        self.assertEqual(snapshot["reports"], [])
        self.assertIn(str(self.directory), snapshot["watchPaths"])
        self.assertFalse(self.directory.exists())

    def test_row_uses_verified_grades_and_detail_preserves_stages_across_revisions(self):
        old, path = self.save(completed=10)
        current, _ = self.save("d", "d", completed=30)
        self.save("f", "e", completed=50, viewer="another")
        report = json.loads(path.read_text())

        def regrader(item, saved, *, root):
            return {
                "model": "fixture",
                "passes": [
                    dict(
                        dimension=p["dimension"],
                        grade="A-",
                        rationale="Checked against the tests.",
                        gaps=[],
                        targetAminus=[],
                    )
                    for p in saved["passes"]
                ],
            }

        verified = grades.history.regrade(old, report, root=self.root, grader=regrader)
        rows = grades.snapshot(self.root)["reports"]
        row = next(r for r in rows if r["requestID"] == old["id"])
        self.assertEqual(row["passes"][3]["grade"], "A-")
        self.assertEqual(row["currentEntryID"], verified["id"])
        detail = grades.show(current["id"], self.root)
        self.assertEqual(len(detail["history"]), 3)
        self.assertEqual({e["head"] for e in detail["history"]}, {"a" * 40, "d" * 40})
        stages = {e["phase"]: e for e in detail["history"] if e["head"] == old["head_sha"]}
        self.assertEqual(stages["original"]["passes"][3]["grade"], "B+")
        self.assertEqual(stages["verified"]["passes"][3]["grade"], "A-")
        self.assertEqual(stages["original"]["checks"], [])
        self.assertEqual(stages["verified"]["checks"][0]["status"], "passed")
        self.assertNotEqual(detail["currentEntryID"], verified["id"])
        grades.artifacts._atomic(path.with_suffix(".state"), {"state": "running"})
        self.assertEqual(grades.show(old["id"], self.root)["currentEntryID"], verified["id"])


if __name__ == "__main__":
    unittest.main()
