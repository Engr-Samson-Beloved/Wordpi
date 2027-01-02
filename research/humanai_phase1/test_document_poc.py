import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import document_poc


class DocumentPocTests(unittest.TestCase):
    def test_smart_chunks_preserve_exact_source_text(self):
        text = (
            "Heading\n\n"
            "First sentence has five words. Second sentence has six words.\n\n"
            + "A long paragraph with no early break. " * 5
        )
        chunks = document_poc.smart_chunks(text, target_words=8)
        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(chunks), text)
        self.assertTrue(all(len(chunk.split()) <= 8 for chunk in chunks))

    def test_partial_export_resumes_completed_chunks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.txt"
            prompt = root / "prompt.txt"
            result = root / "chunks.jsonl"
            partial = root / "partial.txt"
            status = root / "status.json"
            source.write_text("One short sentence.\n\n" + "Second paragraph sentence. " * 8, encoding="utf-8")
            prompt.write_text("Rewrite the supplied text.", encoding="utf-8")
            calls = []

            def fake_call(base_url, model, system_prompt, text, temperature, top_p, max_tokens, timeout):
                calls.append(text)
                return "REWRITE " + text, 0.1, None, "stop"

            command = [
                "document_poc.py", str(source), "--system-prompt", str(prompt),
                "--model", "fixture", "--results", str(result),
                "--partial-output", str(partial), "--status-output", str(status),
                "--target-words", "5",
            ]
            with patch.object(document_poc, "call_model", fake_call), patch.object(sys, "argv", command + ["--max-new-chunks", "1"]):
                document_poc.main()
            first_calls = len(calls)
            first_status = json.loads(status.read_text(encoding="utf-8"))
            self.assertEqual(first_calls, 1)
            self.assertFalse(first_status["complete"])
            self.assertTrue(partial.exists())

            with patch.object(document_poc, "call_model", fake_call), patch.object(sys, "argv", command):
                document_poc.main()
            final_status = json.loads(status.read_text(encoding="utf-8"))
            self.assertTrue(final_status["complete"])
            self.assertEqual(final_status["completed_chunks"], final_status["chunk_count"])
            self.assertEqual(len(calls), final_status["chunk_count"])

    def test_failed_chunk_is_reported_and_can_be_retried(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.txt"
            prompt = root / "prompt.txt"
            result = root / "chunks.jsonl"
            partial = root / "partial.txt"
            status = root / "status.json"
            source_text = "First sentence.\n\n" + "Second paragraph sentence. " * 8
            source.write_text(source_text, encoding="utf-8")
            prompt.write_text("Rewrite the supplied text.", encoding="utf-8")
            calls = []

            def failing_call(base_url, model, system_prompt, text, temperature, top_p, max_tokens, timeout):
                calls.append(text)
                if len(calls) == 2:
                    raise RuntimeError("fixture interruption")
                return "REWRITE " + text, 0.1, None, "stop"

            command = [
                "document_poc.py", str(source), "--system-prompt", str(prompt),
                "--model", "fixture", "--results", str(result),
                "--partial-output", str(partial), "--status-output", str(status),
                "--target-words", "5",
            ]
            with patch.object(document_poc, "call_model", failing_call), patch.object(sys, "argv", command):
                with self.assertRaises(SystemExit):
                    document_poc.main()
            failed_status = json.loads(status.read_text(encoding="utf-8"))
            self.assertEqual(failed_status["completed_chunks"], 1)
            self.assertEqual(failed_status["first_unprocessed_chunk"], 1)
            self.assertIn(source_text.split("\n\n", 1)[1], partial.read_text(encoding="utf-8"))

            def retry_call(base_url, model, system_prompt, text, temperature, top_p, max_tokens, timeout):
                calls.append(text)
                return "REWRITE " + text, 0.1, None, "stop"

            with patch.object(document_poc, "call_model", retry_call), patch.object(sys, "argv", command):
                document_poc.main()
            recovered_status = json.loads(status.read_text(encoding="utf-8"))
            self.assertTrue(recovered_status["complete"])
            self.assertEqual(recovered_status["completed_chunks"], recovered_status["chunk_count"])


if __name__ == "__main__":
    unittest.main()
