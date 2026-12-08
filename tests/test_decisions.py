"""Validate concrete source-backed decisions and case-specific degradation."""
from service.domain import decisions
from tests.test_cycle import EvidenceCase


class SharedDecisionTests(EvidenceCase):
    def test_validation_rejects_bad_fixture_document(self):
        with self.assertRaises(ValueError):
            decisions.validate(self.sample["initial"]["rows"][-1]["record"])

    def test_foreign_question_fields_are_rejected(self):
        with self.assertRaises(ValueError):
            decisions.query(self.sample["request"]["query"] | {"secret": "not-a-question"})

    def test_issued_quotes_are_exact_indexed_text(self):
        self.seed()
        result = self.find()
        originals = {entry["document"]: entry["record"] for entry in self.sample["initial"]["rows"]}
        self.assertEqual(result["decision"], self.sample["first"])
        self.assertTrue(result["citations"])
        for citation in result["citations"]:
            with self.subTest(document=citation["document"]):
                self.assertEqual(citation["quotation"], originals[citation["document"]]["quotation"])
                self.assertEqual(len(citation["reference"]), 64)
                self.assertEqual(citation["edition"], "morning-edition")

    def test_business_constraints_cannot_be_replaced_with_keywords(self):
        self.seed()
        value = self.find(words="unrelated lexical wording")
        self.assertEqual(value["decision"], self.sample["first"])
        self.action("stage", self.sample["revised"])
        self.publish(self.sample["revised"])
        current = self.find(words="unrelated lexical wording")
        self.assertEqual(current["decision"], self.sample["second"])

    def test_first_query_and_follow_up_differ_after_refinement(self):
        self.seed()
        request = self.sample["request"]
        result = self.call("compare-evidence-questions", request | {"against": request["query"] | self.sample["changes"]})
        self.assertNotEqual(result["first"], result["second"])


class ParallelEditionTests(EvidenceCase):
    def test_reports_separate_original_and_target_gaps(self):
        self.seed()
        result = self.find(offset=[0, 48])["decision"]
        self.assertEqual(result["state"], "parallel_span_incomplete")
        self.assertEqual(result["original_gaps"], [[42, 48]])
        self.assertEqual(result["target_gaps"], [[44, 48]])

    def test_source_and_translation_languages_cannot_be_identical(self):
        input_data = self.sample["request"]["query"]
        with self.assertRaises(ValueError):
            decisions.query(input_data | {"target": "zh"})

    def test_pending_competing_text_for_same_span_requires_review(self):
        self.seed()
        self.amend("pending-revision", {"approved": False, "quotation": "Texte partiel en attente."}, source_index=1)
        result = self.find()
        self.assertEqual(result["decision"]["state"], "pending_text_review")
        self.assertIn("pending-revision", {row["document"] for row in result["citations"]})

    def test_paragraphs_from_old_proof_set_do_not_fill_gaps(self):
        self.seed()
        other = self.find(proof_set="review-5")
        self.assertEqual(other["decision"]["state"], "evidence_unavailable")
        self.assertFalse(other["citations"])
