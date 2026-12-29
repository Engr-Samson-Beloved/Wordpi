import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from fastapi.testclient import TestClient
from ghostwriter import config, llm, review_memory, rewrite, style, usage


class TokenEfficiencyTests(unittest.TestCase):
    def test_bundled_guide_is_preserved(self):
        guide = style.load_prompt()
        self.assertTrue(guide)
        self.assertEqual(style.normalize_prompt(guide), guide)

    def test_browser_crlf_is_normalized_without_losing_the_guide(self):
        guide = style.load_prompt()
        browser_prompt = (guide + "\nReviewer note").replace("\n", "\r\n")
        normalized = style.normalize_prompt(browser_prompt)
        self.assertEqual(normalized, guide + "\nReviewer note")
        self.assertEqual(review_memory.profile_key(browser_prompt), review_memory.profile_key(guide))

    def test_reasoning_output_budget_has_room_for_short_passages(self):
        with patch.object(config, "FREEMODEL_OUTPUT_LIMIT", 8192):
            self.assertEqual(config.output_budget(5), 2048)
            self.assertGreaterEqual(config.output_budget(100), 512 + 12 * 100)
            self.assertLessEqual(config.output_budget(10000), 8192)

    def test_oversized_input_is_blocked_before_network(self):
        with patch.object(config, "FREEMODEL_INPUT_CHAR_LIMIT", 2000), patch.object(
            llm.urllib.request, "urlopen"
        ) as send:
            with self.assertRaisesRegex(RuntimeError, "not sent"):
                llm._ask_freemodel("x" * 2001, "guide", 0.4)
            send.assert_not_called()

    def test_browser_request_keeps_examples_off_by_default(self):
        from api import main

        async def no_job(_):
            pass

        with patch.object(main, "_run_job", no_job):
            client = TestClient(main.app)
            response = client.post("/rewrite", files={
                "draft": (None, "A short passage."),
                "prompt_suffix": (None, "Before: nearby text"),
                "use_examples": (None, "false"),
            })
            self.assertEqual(response.status_code, 202)
            job = main._jobs.pop(response.json()["job_id"])
            self.assertFalse(job["use_examples"])
            self.assertTrue(job["system_prompt"].endswith("Before: nearby text"))

    def test_truncated_provider_response_is_logged_and_rejected(self):
        with TemporaryDirectory() as directory, patch.object(usage, "_PATH", Path(directory) / "usage.jsonl"):
            response = io.BytesIO(json.dumps({
                "choices": [{"finish_reason": "length", "message": {"content": "Partial draft"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 1020, "total_tokens": 1120},
            }).encode())
            with patch.dict("os.environ", {"FREEMODEL_API_KEY": "test-key"}), patch.object(
                llm.urllib.request, "urlopen", return_value=response
            ):
                with self.assertRaisesRegex(RuntimeError, "response limit"):
                    llm._ask_freemodel("Input", "Guide", 0.4, max_output_tokens=1024)
            entry = json.loads(usage._PATH.read_text())
            self.assertEqual(entry["finish_reason"], "length")
            self.assertEqual(entry["output_chars"], len("Partial draft"))
            self.assertEqual(entry["total_tokens"], 1120)

    def test_chunks_return_to_eight_sentence_batches(self):
        items = [(i, "word " * 60, None, None) for i in range(1, 18)]
        chunks = rewrite._chunk_sentences(items)
        self.assertEqual([len(chunk) for chunk in chunks], [8, 8, 1])

    def test_failure_stops_submitting_chunks(self):
        with patch.object(config, "REWRITE_MAX_WORKERS", 1), patch.object(
            rewrite, "_rewrite_chunk", side_effect=RuntimeError("failed")
        ) as call:
            with self.assertRaises(RuntimeError):
                rewrite._rewrite_chunks([[(i, "text", None, None)] for i in range(8)], "guide")
        self.assertEqual(call.call_count, 1)

    @patch("ghostwriter.rewrite.llm.ask")
    def test_retry_only_sends_missing_sentences(self, ask):
        ask.side_effect = ['{"1":"New first sentence."}', '{"2":"New second sentence."}']
        result = rewrite._rewrite_chunk([(1, "Old first sentence.", None, None),
                                         (2, "Old second sentence.", None, None)], "guide")
        self.assertEqual(set(result), {1, 2})
        self.assertNotIn("Old first sentence.", ask.call_args.args[0])
        self.assertEqual(ask.call_args.kwargs["purpose"], "rewrite_retry")

    def test_provider_usage_is_recorded_without_content(self):
        with TemporaryDirectory() as directory, patch.object(usage, "_PATH", Path(directory) / "usage.jsonl"):
            response = io.BytesIO(json.dumps({
                "choices": [{"message": {"content": "Private output"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 25, "total_tokens": 125},
            }).encode())
            with patch.dict("os.environ", {"FREEMODEL_API_KEY": "test-key"}), patch.object(
                llm.urllib.request, "urlopen", return_value=response
            ) as send:
                self.assertEqual(llm._ask_freemodel("Private input", "guide", 0.4,
                                                   purpose="rewrite", max_output_tokens=1024), "Private output")
            body = json.loads(send.call_args.args[0].data)
            self.assertEqual(body["max_tokens"], 1024)
            self.assertEqual(usage.summarize()["rewrite"]["reported_tokens"], 125)
            self.assertEqual(usage.summarize()["rewrite"]["output_words"], 2)
            log = usage._PATH.read_text()
            self.assertNotIn("Private", log)
            self.assertNotIn("test-key", log)

    def test_freemodel_overload_retries_once_and_uses_successful_response(self):
        payload = {
            "choices": [{"message": {"content": "Recovered rewrite."}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20},
        }
        with TemporaryDirectory() as directory, patch.object(usage, "_PATH", Path(directory) / "usage.jsonl"), \
             patch.dict("os.environ", {"FREEMODEL_API_KEY": "test-key", "WORDPI_BILLING_ENABLED": "false"}), \
             patch.object(llm, "_request_freemodel", side_effect=[
                 llm.FreeModelTransientError("HTTP 503 empty_answer"), payload
             ]) as request, patch.object(llm.time, "sleep") as sleep:
            result = llm._ask_freemodel("Input", "Guide", 0.4, max_output_tokens=512)
        self.assertEqual(result, "Recovered rewrite.")
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once_with(0.75)

    def test_freemodel_http_503_empty_answer_is_marked_retryable(self):
        error_body = b'{"error":{"message":"The model returned no answer this time.","code":"empty_answer"}}'
        provider_error = HTTPError(
            "https://freemodel.in/v1/chat/completions", 503, "Service Unavailable", {}, io.BytesIO(error_body)
        )
        with patch.dict("os.environ", {"FREEMODEL_API_KEY": "test-key"}), patch.object(
            llm.urllib.request, "urlopen", side_effect=provider_error
        ):
            with self.assertRaisesRegex(llm.FreeModelTransientError, "HTTP 503"):
                llm._request_freemodel("Input", "Guide", 0.4, max_output_tokens=512)

    def test_preferred_feedback_needs_no_model_call(self):
        with TemporaryDirectory() as directory, patch.object(review_memory, "_DB_PATH", Path(directory) / "db"), \
             patch.object(review_memory, "_initialized", False), patch.object(review_memory.llm, "ask") as ask:
            feedback = review_memory.record_feedback("doc", 0, "Original text.", "Draft text.", 0, 5,
                                                     "Use this wording", "Preferred")
            review_memory.repair_feedback(feedback)
            self.assertEqual(review_memory.get_feedback(feedback)["replacement"], "Preferred")
            ask.assert_not_called()


if __name__ == "__main__":
    unittest.main()
