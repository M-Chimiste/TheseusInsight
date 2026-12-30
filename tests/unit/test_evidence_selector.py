import unittest
from unittest.mock import patch

from theseus_insight.research_agent.nodes.evidence_selector import EvidenceSelectorNode


class EvidenceVerdictTests(unittest.TestCase):
    def setUp(self):
        with patch("theseus_insight.research_agent.model_router.get_model_for_node") as model:
            self.node = EvidenceSelectorNode({})
            self.client = model.return_value
            self.client.provider = "text"

    def test_partial_assessment_uses_boolean_before_summary(self):
        self.client.invoke.return_value = (
            '{"sufficiency_assessment": {"is_sufficient": false}, '
            '"selection_summary": "Complete coverage of one region."}'
        )
        result = self.node._assess_sufficiency("Which regions?", ["A", "B"], 3)
        self.assertFalse(result["llm_assessment"])
        self.assertFalse(result["is_sufficient"])

    def test_incomplete_schema_keeps_explicit_positive_verdict(self):
        reply = '```json\n{"sufficiency_assessment": {"is_sufficient": true}}\n```'
        self.assertTrue(self.node._parse_sufficiency_response(reply))

    def test_partial_structured_verdict_avoids_a_second_call(self):
        self.client.provider = "openai"
        for reply, expected in [
            ('{"sufficiency_assessment": {"is_sufficient": false}}', False),
            ('```json\n{"sufficiency_assessment": {"is_sufficient": true}}\n```', True),
            ({"sufficiency_assessment": {"is_sufficient": False}}, False),
        ]:
            with self.subTest(reply=reply):
                self.client.invoke.reset_mock()
                self.client.invoke.return_value = reply
                result = self.node._assess_sufficiency("Which regions?", ["A", "B"], 3)
                self.assertIs(result["llm_assessment"], expected)
                self.client.invoke.assert_called_once()

    def test_missing_structured_verdict_retries_as_text(self):
        self.client.provider = "openai"
        self.client.invoke.side_effect = ['{"sufficiency_assessment": {}}', "Yes."]
        result = self.node._assess_sufficiency("Which regions?", ["A", "B"], 3)
        self.assertTrue(result["llm_assessment"])
        self.assertEqual(self.client.invoke.call_count, 2)
        self.assertNotIn("schema", self.client.invoke.call_args.kwargs)

    def test_invalid_assessment(self):
        for reply in [
            '{"sufficiency_assessment": {"is_sufficient": "false"}}',
            '{"sufficiency_assessment": null}',
            '{"sufficiency_assessment": }',
        ]:
            with self.subTest(reply=reply):
                self.assertFalse(self.node._parse_sufficiency_response(reply))

    def test_text_verdict(self):
        for reply, expected in [
            ("Sufficient knowledge.", True),
            ("Enough data.", True),
            ("Yes, no gaps remain.", True),
            ("No more evidence is needed.", True),
            ("The evidence is sufficient.", True),
            ("The evidence is sufficient to answer the question.", True),
            ("Sufficient evidence: Yes.", True),
            ("Sufficient evidence: No.", False),
            ("Sufficient evidence: Not yet.", False),
            ("Not sufficient or adequate.", False),
            ("The evidence is insufficient.", False),
            ("No, the coverage is incomplete.", False),
            ("Yesterday's study measured rainfall.", False),
            ("Sufficient evidence is lacking.", False),
            ("Sufficient?", False),
            ("", False),
        ]:
            with self.subTest(reply=reply):
                self.assertEqual(self.node._parse_sufficiency_response(reply), expected)
