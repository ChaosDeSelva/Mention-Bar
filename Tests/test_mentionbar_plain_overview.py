import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Resources"))
from mentionbar_explainer_technical import validate_plain_overview


def overview():
    return {
        "title": "Keep a copied list out of search",
        "summary": "A search could reveal a private list on a deal page.",
        "before": "Readers could find words from the list.",
        "after": "Readers can find the rest of the page.",
        "steps": [
            {"title": "Check the page", "detail": "Look for a copied list."},
            {"title": "Keep the searchable parts", "detail": "Leave the copied list out of search."},
        ],
        "takeaway": "The list is still available to people allowed to read it.",
        "technical": {"overview": "Read finished_at in a read-only transaction."},
    }


class PlainOverviewTests(unittest.TestCase):
    def test_checks_all_beginner_fields_including_individual_diagram_nodes(self):
        for field in ("title", "summary", "before", "after", "takeaway", "step 2 title", "step 2 detail"):
            with self.subTest(field=field):
                doc = overview()
                if field.startswith("step"):
                    doc["steps"][1][field.split()[-1]] = "Read finished_at."
                else:
                    doc[field] = "Read finished_at."
                with self.assertRaisesRegex(ValueError, field):
                    validate_plain_overview(doc, ValueError)

    def test_rejects_implementation_details_in_a_beginner_diagram(self):
        for wording in (
            "Use a read-only transaction scoped to the org’s schema.",
            "Fail closed.", "Read isClosed.", "Run verifyPage().",
            "Read packages/workflow/helpers.", "Check lookup.sql.", "Return HTTP 409.",
        ):
            with self.subTest(wording=wording):
                doc = overview()
                doc["steps"][0]["detail"] = wording
                with self.assertRaisesRegex(ValueError, "step 1 detail"):
                    validate_plain_overview(doc, ValueError)

    def test_products_and_technical_implementation_details_stay_readable(self):
        doc = overview()
        doc["summary"] = "You can see the same alert on your iPhone and in macOS."
        self.assertIs(validate_plain_overview(doc, ValueError), doc)
