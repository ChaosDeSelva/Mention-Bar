import copy
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Resources"))
import mentionbar_review_panel as panel

HEAD, BASE = "a" * 40, "b" * 40
ITEM = {
    "id": "7" * 64,
    "repository": "owner/repo",
    "number": 7,
    "url": "https://github.com/owner/repo/pull/7",
    "head_sha": HEAD,
    "base_sha": BASE,
    "viewer": "reader",
}
LINES = "def use(value):\n    return value + 1\n\ndef call():\n    return use(0)\n"
PACK = {
    "head": HEAD,
    "base": BASE,
    "repository": "owner/repo",
    "number": 7,
    "viewer": "reader",
    "repo_dir": "/tmp/pinned",
    "files": [{"path": "src.py", "start_line": 10, "revision": HEAD, "content": LINES}],
    "diff": [{"filename": "src.py", "patch": ""}],
    "ci": {
        "head": HEAD,
        "status": "success",
        "complete": True,
        "checks": [{"name": "Tests", "conclusion": "success"}],
    },
    "coverage": "Pinned source and callers inspected.",
    "complete_sources": True,
    "complete_diff": True,
}
CITE = {"path": "src.py", "line": 11, "quote": "return value + 1"}
RELATED = {"path": "src.py", "line": 14, "quote": "return use(0)"}
PASS = {
    "grade": "B+",
    "confidence": 85,
    "rationale": "Verified the return value and caller.",
    "coverage": "sufficient",
    "checked": [{**CITE, "reason": "Read the return contract."}],
    "gaps": [],
    "findings": [],
}
FINDING = {
    **CITE,
    "severity": "MEDIUM",
    "title": "Keep the zero case at zero",
    "effect": "The caller receives one for zero.",
    "remedy": "Preserve zero before applying the adjustment.",
    "challenge": "The caller expects the literal zero.",
    "claim_complete": True,
    "corroborating": RELATED,
}


class PanelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.pack = copy.deepcopy(PACK)
        self.raw = copy.deepcopy(PASS)
        self.gate = {"head": HEAD, "base": BASE, "status": "marked"}
        source = SimpleNamespace(
            context_pack=Mock(side_effect=lambda item, **kw: copy.deepcopy(self.pack)),
            review_gate=Mock(side_effect=lambda item, mark=False: self.gate),
            checks=Mock(side_effect=lambda item: self.pack["ci"]),
            read_source=Mock(),
            search_source=Mock(),
        )
        checks = Mock(
            return_value={
                "scope": "pinned checks",
                "checks": [{"name": "Test", "status": "passed", "detail": "exit 0"}],
            }
        )
        self.source = source

        def reviewer(data, *args, **kw):
            if "candidates" in data:
                return {
                    "decisions": [
                        {
                            "id": i,
                            "decision": "accept",
                            "reason": "The caller confirms this condition.",
                            "evidence": RELATED,
                        }
                        for i in data["candidates"]
                    ]
                }
            return copy.deepcopy(self.raw)

        self.run = Mock(side_effect=reviewer)
        self.grader = Mock(
            side_effect=lambda item, report, **kwargs: {
                "model": "fixture",
                "passes": [
                    {**{k: seat[k] for k in ("dimension", "grade", "rationale", "gaps")}, "targetAminus": []}
                    for seat in report["passes"]
                ],
            }
        )
        for patcher in (
            patch.object(panel, "_sources", return_value=(source, checks)),
            patch.object(panel.local, "subscription_json", self.run),
            patch("mentionbar_regrade.grade", self.grader),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        rows = [
            (name, "Trace the code", "sonnet" if name in ("Test coverage", "Maintainability") else "opus")
            for name in panel.SEATS
        ]
        patcher = patch.object(panel, "_rubrics", return_value=(rows, "Read the local rubric.", "h" * 64))
        patcher.start()
        self.addCleanup(patcher.stop)

    def complete(self, paths=()):
        return panel.run_panel(ITEM, root=self.root, evidence_paths=paths)

    def verify(self, **kwargs):
        return panel.require_panel(ITEM, root=self.root, **kwargs)

    def test_six_separate_reviewers_get_distinct_dimensions_without_others_answers(self):
        report = self.complete(["src.py"])
        self.assertEqual([s["dimension"] for s in report["passes"]], list(panel.SEATS))
        self.assertEqual(self.run.call_count, 6)
        self.grader.assert_called_once()
        for call in self.run.call_args_list:
            self.assertNotIn("repo_dir", call.args[0])
            self.assertNotIn("passes", call.args[0])
            self.assertIn("11:     return value + 1", call.args[0]["files"][0]["lines"])
        self.source.review_gate.assert_called_once_with(ITEM, mark=True)
        self.assertEqual(report["public_feedback"], "")
        self.assertEqual(self.verify(clean=True)["request_id"], ITEM["id"])
        self.assertEqual(panel.panel_status(ITEM, root=self.root)["state"], "complete")
        self.assertEqual(self.complete(), report)
        self.assertEqual(self.run.call_count, 6)
        self.assertEqual(report["evidence_paths"], ["src.py"])
        _, path, _, _ = panel._paths(ITEM, self.root)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_false_source_citations_and_questions_do_not_reach_hook_or_public_report(self):
        for wrong in (
            dict(FINDING, line=12),
            dict(FINDING, corroborating=CITE),
            dict(FINDING, claim_complete=False),
            dict(FINDING, title="Could this break?"),
            dict(FINDING, remedy="Rerun CI to confirm."),
        ):
            self.raw["findings"] = [wrong]
            with self.subTest(wrong=wrong), self.assertRaises(panel.PanelError):
                self.complete()
            self.assertEqual(panel.panel_status(ITEM, root=self.root)["state"], "failed")
            self.source.review_gate.assert_not_called()

    def test_real_findings_only_form_public_comment_ci_failure_or_unrelated_binary_does_not_suppress_them(
        self,
    ):
        self.raw["findings"] = [FINDING]
        self.raw["gaps"] = ["An unrelated image was excluded."]
        self.raw["coverage"] = "limited"
        self.pack["complete_diff"] = False
        self.pack["ci"]["status"] = "failure"
        report = self.complete()
        public = report["public_feedback"]
        self.assertEqual(public.count(FINDING["title"]), 1)
        self.assertIn("src.py:11", public)
        self.assertNotIn(FINDING["challenge"], public)
        self.assertNotIn("B+", public)
        self.assertEqual(self.verify(refresh_evidence=True)["public_feedback"], public)
        with self.assertRaises(panel.PanelError):
            self.verify(clean=True)

    def test_adjudicator_rejects_a_missing_test_claim_using_existing_unchanged_test(self):
        self.raw["findings"] = [dict(FINDING, title="The zero input has no test")]
        test_ref = {"path": "test_src.py", "line": 300, "quote": "assert use(0) == 1"}

        def read(item, filename, start_line, lines):
            if filename != "test_src.py":
                raise ValueError()
            return {
                "path": filename,
                "start_line": start_line,
                "total_lines": 300,
                "revision": HEAD,
                "content": "\n" * 299 + "assert use(0) == 1",
            }

        self.source.read_source.side_effect = read

        def reviewer(data, *args, **kw):
            if "candidates" in data:
                self.assertTrue(any("300: assert use(0)" in f["lines"] for f in data["files"]))
                return {
                    "decisions": [
                        {
                            "id": i,
                            "decision": "disproved",
                            "reason": "Existing caller test covers zero.",
                            "evidence": test_ref,
                        }
                        for i in data["candidates"]
                    ]
                }
            return self.raw

        self.run.side_effect = reviewer
        result = self.complete()
        self.assertTrue(any(s["findings"] for s in result["passes"]))
        self.assertEqual(result["public_feedback"], "")
        self.assertTrue(all(d["decision"] == "disproved" for d in result["adjudication"].values()))

    def test_absent_checks_and_missing_grades_fail_clean_missing_grades_also_fail_publication(self):
        self.pack["ci"].update(status="pending", complete=False)
        self.complete()
        with self.assertRaises(panel.PanelError):
            self.verify(clean=True, refresh_evidence=True)
        with tempfile.TemporaryDirectory() as other:
            self.root = Path(other)
            self.raw.update(grade=None, coverage="insufficient", gaps=["Missing caller implementation."])
            self.complete()
            self.source.review_gate.assert_called_with(ITEM, mark=False)
            with self.assertRaises(panel.PanelError):
                self.verify()

    def test_refresh_rechecks_trusted_marker_and_revision(self):
        self.complete()
        self.gate["status"] = "blocked"
        with self.assertRaises(panel.PanelError):
            self.verify(refresh_evidence=True)
        self.gate["status"] = "passed"
        self.pack["ci"]["head"] = BASE
        with self.assertRaises(panel.PanelError):
            self.verify(refresh_evidence=True)

    def test_uninspected_context_can_be_fetched_and_line_citation_proven(self):
        requested = {"requests": [{"op": "read", "path": "caller.py", "start": 9}]}
        self.source.read_source.return_value = {
            "path": "caller.py",
            "start_line": 9,
            "revision": HEAD,
            "content": "call(42)",
        }
        second = dict(
            PASS,
            checked=[{"path": "caller.py", "line": 9, "quote": "call(42)", "reason": "Verified the caller."}],
        )
        run = Mock(side_effect=[requested, second])
        result = panel._seat(
            ("Architecture", "scope", "opus"), "rules", PACK, ITEM, self.root, self.source, run
        )
        self.assertEqual(result["checked"][0]["path"], "caller.py")
        self.assertEqual(run.call_count, 2)

    def test_context_retry_is_bounded_and_only_new_files_enable_it(self):
        self.raw["gaps"] = ["Check a caller."]
        first = self.complete(["src.py"])
        self.assertEqual(first["round"], 1)
        self.assertEqual(self.complete(["src.py"])["round"], 1)
        second = self.complete(["caller.py"])
        self.assertEqual(second["round"], 2)
        self.assertEqual(second["evidence_paths"], ["src.py", "caller.py"])
        self.assertEqual(self.complete(["extra.py"])["round"], 2)
        self.assertEqual(self.run.call_count, 12)
        with self.assertRaises(panel.PanelError):
            self.complete(["../secret.txt"])

    def test_missing_or_unmatched_source_never_calls_the_model(self):
        self.pack["head"] = BASE
        with self.assertRaises(panel.PanelError):
            self.complete()
        self.run.assert_not_called()
        self.source.review_gate.assert_not_called()

    def test_verification_regrade_failure_preserves_original_and_retries_without_repeating_panel(self):
        from mentionbar_grade_history import entries

        retry = self.grader.side_effect
        self.grader.side_effect = panel.PanelError("subscription unavailable")
        original = self.complete()
        self.assertEqual(self.verify(clean=True), original)
        self.assertEqual([e["stage"] for e in entries(original, root=self.root)], ["original"])
        status = panel.start_panel(ITEM, root=self.root)
        self.assertEqual(status["state"], "complete")
        self.assertEqual(status["gradeHistoryError"], "subscription unavailable")
        self.grader.side_effect = retry
        self.assertEqual(self.complete(), original)
        self.assertEqual([e["stage"] for e in entries(original, root=self.root)], ["original", "verified"])
        self.assertEqual(self.run.call_count, 6)
        self.assertEqual(self.grader.call_count, 2)

    def test_failed_dimension_does_not_mark_hook_or_repeat_successful_independent_passes(self):
        def interrupted(packet, store, deadline, **args):
            if "Dimension: Security." in args["prompt"]:
                raise panel.local.ClaudeUnavailable("temporarily unavailable")
            return copy.deepcopy(PASS)

        self.run.side_effect = interrupted
        with self.assertRaisesRegex(panel.PanelError, "Security"):
            self.complete()
        self.source.review_gate.assert_not_called()
        self.assertEqual(self.run.call_count, 6)
        self.run.side_effect = lambda *a, **kw: copy.deepcopy(PASS)
        self.assertEqual(len(self.complete()["passes"]), 6)
        self.assertEqual(self.run.call_count, 7)
        self.source.review_gate.assert_called_once_with(ITEM, mark=True)


if __name__ == "__main__":
    unittest.main()
