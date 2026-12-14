import copy
import stat
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Resources"))
import mentionbar_grade_history as history
import mentionbar_review_panel as panel


class HistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.item = dict(
            id="a" * 64,
            url="https://github.com/owner/repo/pull/7",
            head_sha="b" * 40,
            base_sha="c" * 40,
            number=7,
            viewer="me",
            repository="owner/repo",
        )
        self.report = self.make_report(self.item)
        self.grader = Mock(side_effect=self.grade)

    def make_report(self, item):
        passes = [
            dict(
                dimension=dimension,
                grade="B+",
                rationale="Original rationale.",
                gaps=["Initial gap."],
                checked=[dict(path="source", line=10, reason="Checked the caller.")],
                findings=[],
            )
            for dimension in panel.SEATS
        ]
        passes[3]["findings"].append({"title": "Add a deletion test."})
        return dict(
            **panel._identity(item),
            version=2,
            rubric="rubric",
            completed_at=100,
            passes=passes,
            adjudication={
                "Test coverage/1": {
                    "decision": "disproved",
                    "reason": "An existing test covers deletion.",
                    "evidence": {"path": "test", "line": 20},
                }
            },
            local_checks={"checks": [dict(name="Tests", status="passed", command="go test", detail="OK")]},
            public_feedback="",
        )

    def grade(self, item, report, **kwargs):
        return {
            "model": "test Claude",
            "passes": [
                dict(
                    dimension=name,
                    grade="A-",
                    rationale="The evidence supports A-.",
                    gaps=[],
                    targetAminus=[],
                    checked=[{"path": "test", "line": 20, "reason": "Verified deletion."}],
                )
                for name in panel.SEATS
            ],
        }

    def save(self):
        return history.regrade(self.item, self.report, root=self.root, grader=self.grader)

    def test_read_is_local_and_no_history_files_are_created_for_existing_panel(self):
        events = history.entries(self.report, root=self.root)
        self.assertFalse(list(self.root.iterdir()))
        self.assertEqual([e["stage"] for e in events], ["original"])
        self.assertEqual(history.current(self.report, events)["passes"][3]["grade"], "B+")
        self.assertEqual(events[0]["passes"][3]["findings"], [])

    def test_concurrent_readers_and_retries_share_one_regrade_and_immutable_entries(self):
        with ThreadPoolExecutor(2) as pool:
            a, b = list(pool.map(lambda _: self.save(), range(2)))
        self.assertEqual(a, b)
        self.grader.assert_called_once()
        events = history.entries(self.report, root=self.root)
        self.assertEqual([e["stage"] for e in events], ["original", "verified"])
        self.assertEqual(history.current(self.report, events), b)
        self.assertEqual(b["passes"][3]["findings"][0]["decision"], "disproved")
        self.assertEqual(b["checks"][0]["status"], "passed")
        self.assertEqual(b["passes"][3]["checked"][-1]["line"], 20)
        store = self.root / "review-grade-history"
        self.assertEqual(stat.S_IMODE(store.stat().st_mode), 0o700)
        saved = {p: p.read_bytes() for p in store.glob("*.json")}
        for p in saved:
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        self.report["local_checks"]["checks"][0]["status"] = "failed"
        self.assertEqual(history.current(self.report, events)["stage"], "original")
        self.save()
        self.assertEqual(self.grader.call_count, 2)
        self.assertEqual(len(history.entries(self.report, root=self.root)), 3)
        for p, data in saved.items():
            self.assertEqual(p.read_bytes(), data)

    def test_rounds_commits_accounts_and_prs_are_distinct(self):
        self.save()
        self.report["round"] = 2
        self.report["passes"][0]["grade"] = "A"
        self.save()
        self.item = dict(self.item, head_sha="d" * 40, id="d" * 64)
        self.report = self.make_report(self.item)
        self.save()
        events = history.entries(self.report, root=self.root)
        self.assertEqual(len(events), 6)
        self.assertEqual({e["head"] for e in events}, {"b" * 40, "d" * 40})
        self.assertEqual(history.current(self.report, events)["head"], "d" * 40)
        for kwargs in ({"viewer": "other"}, {"url": "https://github.com/owner/repo/pull/8", "number": 8}):
            other = self.make_report(dict(self.item, **kwargs))
            self.assertEqual(len(history.entries(other, root=self.root)), 1)
        self.assertEqual(self.grader.call_count, 3)

    def test_model_failure_saves_original_and_readers_ignore_unsafe_history(self):
        self.grader.side_effect = panel.PanelError("Claude is unavailable")
        with self.assertRaises(panel.PanelError):
            self.save()
        stored = history.persisted(self.item["url"], self.item["viewer"], root=self.root)
        self.assertEqual(len(stored), 1)
        store = self.root / "review-grade-history"
        path = next(store.glob("*.json"))
        path.chmod(0o644)
        self.assertEqual(history.persisted(self.item["url"], self.item["viewer"], root=self.root), [])
        with self.assertRaises(panel.PanelError):
            self.save()
        self.assertEqual(self.grader.call_count, 1)

    def test_malformed_saved_pass_or_round_does_not_hide_other_entries(self):
        verified = self.save()
        store = self.root / "review-grade-history"
        path = history._record_path(store, verified["url"], verified["viewer"], verified["id"])
        for damage in (
            lambda e: e.pop("round"),
            lambda e: e["passes"][3].pop("rationale"),
            lambda e: e["passes"][0].update(checked=[{}]),
            lambda e: e.update(checks=[{}]),
        ):
            with self.subTest(damage=damage):
                broken = copy.deepcopy(verified)
                damage(broken)
                history.local._atomic(path, broken)
                self.assertFalse(history.has_verified(self.report, root=self.root))
                self.assertEqual(
                    [e["stage"] for e in history.entries(self.report, root=self.root)], ["original"]
                )
