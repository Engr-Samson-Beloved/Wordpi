import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ghostwriter import review_memory


class ReviewMemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.path_patch = patch.object(review_memory, "_DB_PATH", Path(self.temp.name) / "memory.sqlite3")
        self.init_patch = patch.object(review_memory, "_initialized", False)
        self.path_patch.start()
        self.init_patch.start()

    def tearDown(self):
        self.init_patch.stop()
        self.path_patch.stop()
        self.temp.cleanup()

    def test_reviewed_correction_guides_later_rewrites(self):
        source = "The public library provides information resources to residents."
        draft = "The public library supplies very good information resources to residents."
        selected = "very good"
        start = draft.index(selected)
        feedback_id = review_memory.record_feedback(
            "document", 0, source, draft, start, start + len(selected), "Avoid vague praise", "",
        )
        self.assertTrue(review_memory.begin_repair(feedback_id))
        with patch.object(review_memory.llm, "ask", return_value=json.dumps({
            "diagnosis": "The draft adds vague praise.", "replacement": "accessible",
        })) as ask:
            review_memory.repair_feedback(feedback_id)
        self.assertIn(source, ask.call_args.args[0])
        self.assertEqual(review_memory.get_feedback(feedback_id)["status"], "repaired")
        final = draft.replace(selected, "accessible")
        self.assertEqual(review_memory.approve_feedback([feedback_id], "document", 0, final), 1)
        guide = review_memory.style.load_prompt()
        augmented = review_memory.augment_prompt(guide, source)
        self.assertIn("approved_wording", augmented)
        self.assertIn("accessible", augmented)
        self.assertEqual(review_memory.augment_prompt("A different voice guide", source), "A different voice guide")

    def test_unchanged_flag_is_not_promoted(self):
        draft = "The library is very good."
        start = draft.index("very good")
        feedback_id = review_memory.record_feedback(
            "document", 0, draft, draft, start, start + len("very good"), "Too vague", "",
        )
        self.assertEqual(review_memory.approve_feedback([feedback_id], "document", 0, draft), 0)
        self.assertEqual(review_memory.get_feedback(feedback_id)["status"], "recorded")

    def test_feedback_examples_are_scoped_to_wallet_user(self):
        draft = "The study offers a valuable discussion."
        start = draft.index("valuable")
        first = review_memory.record_feedback(
            "doc-a", 0, draft, draft, start, start + len("valuable"), "Avoid this vague adjective", "", user_id="user-a",
        )
        second = review_memory.record_feedback(
            "doc-b", 0, draft, draft, start, start + len("valuable"), "Use a concrete description", "", user_id="user-b",
        )
        self.assertIsNone(review_memory.get_feedback(first, user_id="user-b"))
        guide = review_memory.style.load_prompt()
        first_examples = review_memory.augment_prompt(guide, draft, user_id="user-a")
        second_examples = review_memory.augment_prompt(guide, draft, user_id="user-b")
        self.assertIn("Avoid this vague adjective", first_examples)
        self.assertNotIn("Use a concrete description", first_examples)
        self.assertIn("Use a concrete description", second_examples)
        self.assertNotIn("Avoid this vague adjective", second_examples)


if __name__ == "__main__":
    unittest.main()
