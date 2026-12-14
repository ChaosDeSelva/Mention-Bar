import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Resources"))
import mentionbar_regrade as g


class RegradeTests(unittest.TestCase):
    def test_candidate_test_source_includes_unchanged_internal_tests_and_cited_dependency(self):
        changed = "db/access.go\0db/access_integration_test.go\0"
        names = changed + "db/access_internal_test.go\0db/cut.go\0db/cut_test.go\0db/unrelated_test.go\0"
        ref = {"path": "db/cut.go", "line": 2}
        report = {"base": "a" * 40, "head": "b" * 40, "passes": [{"checked": [ref]}], "adjudication": {}}
        with (
            patch.object(
                g.source, "_git", side_effect=[(changed.encode(), False), (names.encode(), False)]
            ) as git,
            patch.object(g.source, "_source_lines", return_value=["package db", "an assertion"]) as read,
        ):
            evidence = g._pinned_sources("/pinned", report)
        files = {f["path"] for f in evidence["files"]}
        self.assertIn("db/access_internal_test.go", files)
        self.assertIn("db/cut_test.go", files)
        self.assertNotIn("db/unrelated_test.go", files)
        self.assertIn(report["base"] + "..." + report["head"], git.call_args_list[0].args)
        self.assertTrue(all(call.args[1] == report["head"] for call in read.call_args_list))
        self.assertFalse(evidence["unavailableOrPartialFiles"])

    def test_verified_grades_require_exact_dimensions_thresholds_and_real_citations(self):
        files = [{"path": "a.go", "numberedLines": "8: return theValue"}]
        rows = [
            {
                "dimension": d,
                "grade": "A-",
                "rationale": "Checks passed.",
                "gaps": [],
                "targetAminus": [],
                "evidence": [
                    {"path": "a.go", "line": 8, "quote": "return theValue", "reason": "The exact statement."}
                ],
            }
            for d in g.panel.SEATS
        ]
        rows[3].update(grade="B+", targetAminus=["Exercise this return for this specific input."])
        self.assertEqual(g._normalize({"passes": rows}, files)["passes"][3]["grade"], "B+")
        rows[3].update(grade=None)
        self.assertIsNone(g._normalize({"passes": rows}, files)["passes"][3]["grade"])
        for key, value in [
            ("grade", "C++"),
            ("dimension", "made up"),
            ("targetAminus", []),
            ("evidence", [{"path": "a.go", "line": 9, "quote": "return theValue", "reason": "bad"}]),
        ]:
            bad = copy.deepcopy(rows)
            bad[3][key] = value
            with self.subTest(key=key), self.assertRaises(g.panel.PanelError):
                g._normalize({"passes": bad}, files)

    def test_different_rubric_or_ci_commit_never_calls_claude(self):
        for digest, ci in [("different", "head"), ("same", "changed")]:
            with (
                patch.object(g.panel, "_verified"),
                patch.object(g.panel, "_rubrics", return_value=([], "rubric", "same")),
                patch.object(g.local, "subscription_json") as ask,
                self.assertRaises(g.panel.PanelError),
            ):
                g.grade({}, {"rubric": digest, "head": "head", "ci": {"head": ci}}, root=Path("/private"))
            ask.assert_not_called()


if __name__ == "__main__":
    unittest.main()
