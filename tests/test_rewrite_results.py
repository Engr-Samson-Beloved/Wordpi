import unittest
from unittest.mock import patch

from ghostwriter import billing, rewrite


class RewriteResultTests(unittest.TestCase):
    def test_json_and_numbered_responses(self):
        parse = rewrite._parse_rewrite_response
        self.assertEqual(parse('Here is the result:\n```json\n{"4":"New wording."}\n```', {4}), {4: "New wording."})
        self.assertEqual(parse("**4.** New wording.", {4}), {4: "New wording."})
        self.assertEqual(parse("5. Wrong number.", {4}), {})

    @patch("ghostwriter.rewrite.llm.ask")
    def test_missing_response_never_falls_back_to_source(self, ask):
        ask.return_value = '{"1":"A fresh sentence."}'
        with self.assertRaises(rewrite.RewriteResultError):
            rewrite.rewrite_document(
                "The first sentence is long enough. The second sentence is also long enough.",
                "A clear voice.", force_rewrite=True,
            )

    @patch("ghostwriter.rewrite.llm.ask")
    def test_unchanged_response_is_reported(self, ask):
        ask.return_value = '{"1":"The library opens early every morning."}'
        with self.assertRaisesRegex(rewrite.RewriteResultError, "original text unchanged"):
            rewrite.rewrite_document("The library opens early every morning.", "A clear voice.", force_rewrite=True)

    @patch("ghostwriter.rewrite.llm.ask")
    def test_explicit_short_section_is_sent_to_model(self, ask):
        ask.return_value = '{"1":"Come in."}'
        self.assertEqual(rewrite.rewrite_document("Enter here.", "A clear voice.", force_rewrite=True), "Come in.")
        ask.assert_called_once()

    @patch("ghostwriter.rewrite.llm.ask")
    def test_near_copy_is_rewritten_again(self, ask):
        ask.side_effect = [
            '{"1":"The public library provides important information resources to residents."}',
            '{"1":"Residents can draw on the library’s wide range of information resources."}',
        ]
        result = rewrite.rewrite_document(
            "The public library provides many important information resources to residents.",
            "The author writes in a direct, personal voice.",
            force_rewrite=True,
        )
        self.assertIn("Residents can draw on", result)
        self.assertEqual(ask.call_count, 2)
        self.assertIn("too close to the original", ask.call_args_list[1].args[0])

    @patch("ghostwriter.rewrite.llm.ask")
    def test_wallet_shortage_during_optional_voice_pass_keeps_completed_draft(self, ask):
        ask.side_effect = [
            '{"1":"The public library provides important information resources to residents."}',
            billing.WalletInsufficientBalanceError(
                "This request needs a safety reserve of 5,216 PI tokens."
            ),
        ]
        warnings = []
        result = rewrite.rewrite_document(
            "The public library provides many important information resources to residents.",
            "The author writes in a direct, personal voice.",
            force_rewrite=True,
            warnings=warnings,
        )
        self.assertEqual(result, "The public library provides important information resources to residents.")
        self.assertEqual(ask.call_count, 2)
        self.assertTrue(warnings and "best completed draft" in warnings[0])

    @patch("ghostwriter.rewrite.llm.ask")
    def test_heading_preserved_for_document_rewrite(self, ask):
        self.assertEqual(rewrite.rewrite_document("CHAPTER ONE", "A clear voice."), "CHAPTER ONE")
        ask.assert_not_called()


if __name__ == "__main__":
    unittest.main()
