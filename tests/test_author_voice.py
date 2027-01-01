from io import BytesIO
import json
import os
import tempfile
import urllib.error
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from api import main
from ghostwriter import billing, config, llm


class AuthorVoiceApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_paths = billing.DATA_DIR, billing.DB_PATH, billing.SESSION_SECRET_PATH
        billing.DATA_DIR = Path(self.temp_dir.name) / "data"
        billing.DB_PATH = billing.DATA_DIR / "billing.sqlite3"
        billing.SESSION_SECRET_PATH = billing.DATA_DIR / "session.secret"
        self.env = patch.dict(os.environ, {
            "WORDPI_DATABASE_URL": "",
            "WORDPI_BILLING_ENABLED": "false",
            "KORAPAY_SECRET_KEY": "",
            "WORDPI_FREEMODEL_API_KEY": "",
            "WORDPI_TEST_REFILL_ENABLED": "false",
        }, clear=False)
        self.env.start()
        self.client = TestClient(main.app)
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.env.stop()
        billing.DATA_DIR, billing.DB_PATH, billing.SESSION_SECRET_PATH = self.old_paths
        self.temp_dir.cleanup()

    def test_create_document_uses_saved_author_profile_and_returns_draft(self):
        with patch.object(main.ghostwriter.llm, "ask", return_value="# Study of learning\n\nA first paragraph in the author's voice.") as ask:
            response = self.client.post(
                "/author/document",
                headers={"Origin": "http://testserver"},
                json={
                    "title": "Study of learning",
                    "topic": "Explain the place of digital learning in public education.",
                    "audience": "School administrators",
                    "instructions": "Include teacher access and student participation.",
                    "target_words": 600,
                },
            )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["title"], "Study of learning")
        self.assertIn("A first paragraph", payload["text"])
        self.assertTrue(payload["job_id"].startswith("author-document-"))
        self.assertEqual(ask.call_args.args[0].count("Document title:"), 1)
        self.assertIn("AUTHOR-VOICE ORIGINAL DOCUMENT DRAFTING RULES", ask.call_args.args[1])
        self.assertEqual(ask.call_args.kwargs["purpose"], "author_document")
        self.assertEqual(ask.call_args.kwargs["max_output_tokens"], 1620)

    def test_chat_uses_author_voice_and_keeps_conversation_context(self):
        with patch.object(
            main.review_memory, "augment_prompt", return_value="AUTHOR PROFILE WITH APPROVED EXAMPLE"
        ) as augment, patch.object(
            main.ghostwriter.llm, "ask", return_value="Students need access to books and learning materials."
        ) as ask, patch.object(
            main.ghostwriter.rewrite, "rewrite_document",
            return_value="Furthermore, books and learning materials help students improve their knowledge.",
        ) as rewrite:
            response = self.client.post(
                "/author/chat",
                headers={"Origin": "http://testserver"},
                json={"messages": [
                    {"role": "user", "content": "I am writing about digital learning."},
                    {"role": "assistant", "content": "What part should we consider?"},
                    {"role": "user", "content": "Help me explain student access."},
                ]},
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("student access", ask.call_args.args[0])
        self.assertIn("digital learning", ask.call_args.args[0])
        self.assertIn("neutral wording at this stage", ask.call_args.args[1])
        self.assertEqual(ask.call_args.kwargs["purpose"], "author_chat_draft")
        augment.assert_called_once()
        self.assertIn("AUTHOR-VOICE CHAT REWRITE RULES", augment.call_args.args[0])
        self.assertIn("student access", augment.call_args.args[0])
        self.assertEqual(augment.call_args.kwargs["user_id"], None)
        self.assertEqual(rewrite.call_args.args[0], "Students need access to books and learning materials.")
        self.assertEqual(rewrite.call_args.args[1], "AUTHOR PROFILE WITH APPROVED EXAMPLE")
        self.assertTrue(rewrite.call_args.kwargs["force_rewrite"])
        self.assertEqual(response.json()["reply"], "Furthermore, books and learning materials help students improve their knowledge.")
        self.assertTrue(response.json()["voice_applied"])

    def test_chat_comparison_reuses_the_same_draft_with_document_section_rewrite(self):
        draft = "Students need access to books and learning materials."
        with patch.object(
            main.ghostwriter.llm, "ask", return_value=draft
        ) as ask, patch.object(
            main.review_memory, "augment_prompt", return_value="CHAT AUTHOR PROFILE"
        ), patch.object(
            main.ghostwriter.rewrite, "rewrite_document", return_value="HumanAI version."
        ) as rewrite, patch.object(
            main.ghostwriter.style, "load_prompt", return_value="DOCUMENT AUTHOR PROFILE"
        ), patch.object(
            main, "_rewrite_document_part", return_value="Rewrite section version."
        ) as section_rewrite:
            response = self.client.post(
                "/author/chat",
                headers={"Origin": "http://testserver"},
                json={
                    "messages": [{"role": "user", "content": "Help me explain student access."}],
                    "compare_document_rewrite": True,
                },
            )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(ask.call_count, 1)
        self.assertEqual(rewrite.call_args.args[0], draft)
        section_rewrite.assert_called_once_with(draft, "DOCUMENT AUTHOR PROFILE", True, "", None)
        self.assertEqual(payload["reply"], "HumanAI version.")
        self.assertEqual(payload["comparison_draft"], draft)
        self.assertEqual(payload["comparison_reply"], "Rewrite section version.")
        self.assertEqual(payload["comparison_warning"], "")

    def test_chat_rejects_history_without_latest_user_message(self):
        response = self.client.post(
            "/author/chat",
            headers={"Origin": "http://testserver"},
            json={"messages": [{"role": "assistant", "content": "A previous answer."}]},
        )
        self.assertEqual(response.status_code, 422)

    def test_author_voice_requests_require_same_origin(self):
        response = self.client.post(
            "/author/chat",
            json={"messages": [{"role": "user", "content": "Hello."}]},
        )
        self.assertEqual(response.status_code, 403)

    def test_clear_browser_data_removes_local_keys_and_wordpi_cookies(self):
        with patch.object(main.billing, "enabled", return_value=False), patch.object(
            main.local_settings, "save"
        ) as save:
            response = self.client.post(
                "/privacy/clear-browser-data",
                headers={"Origin": "http://testserver"},
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["local_keys_cleared"])
        save.assert_called_once_with({
            "gemini_api_key": "",
            "freemodel_api_key": "",
            "groq_api_key": "",
        })
        self.assertIn("wordpi_account_session=", response.headers.get("set-cookie", ""))
        self.assertIn("wordpi_wallet_session=", response.headers.get("set-cookie", ""))

    def test_clear_browser_data_keeps_anonymous_wallet_cookie_with_value(self):
        with patch.object(main.billing, "enabled", return_value=True), patch.object(
            main.billing, "anonymous_wallet_user", return_value="wallet-user"
        ), patch.object(main.billing, "_wallet_has_pending_value", return_value=True), patch.object(
            main.local_settings, "save"
        ) as save:
            response = self.client.post(
                "/privacy/clear-browser-data",
                headers={"Origin": "http://testserver"},
                cookies={"wordpi_wallet_session": "signed-wallet-cookie"},
            )

        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("anonymous wallet", response.json()["detail"])
        self.assertNotIn("set-cookie", response.headers)
        save.assert_not_called()

    def test_billing_status_identifies_the_safe_key_source(self):
        with patch.object(main.billing, "enabled", return_value=False), patch.object(
            main.config, "LLM_PROVIDER", "freemodel"
        ), patch.object(main.config, "FREEMODEL_MODEL", "gemini-3.8-flash"), patch.object(
            main.local_settings, "public_status", return_value={
                "freemodel_configured": True,
                "freemodel_key_source": "saved locally",
                "gemini_configured": False,
                "gemini_key_source": "not configured",
                "groq_configured": False,
                "groq_key_source": "not configured",
            }
        ):
            response = self.client.get("/billing/status")

        self.assertEqual(response.status_code, 200, response.text)
        runtime = response.json()["author_voice_generation"]
        self.assertEqual(runtime["model"], "gemini-3.8-flash")
        self.assertEqual(runtime["key_source"], "saved in local Settings")
        self.assertFalse(runtime["wallet_billing_enabled"])

    def test_paid_model_error_names_the_local_key_source(self):
        detail = json.dumps({"error": {"message": "Gemini 3.8 Flash is a paid model", "code": "upgrade_required"}}).encode()
        error = urllib.error.HTTPError("https://freemodel.in/v1/chat/completions", 403, "Forbidden", {}, BytesIO(detail))
        with patch.dict(os.environ, {config.FREEMODEL_API_KEY: "local-test-key"}, clear=False), patch.object(
            billing, "enabled", return_value=False
        ), patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaisesRegex(RuntimeError, "local FreeModel settings.*does not have access"):
                llm._request_freemodel("Say OK", "Reply only OK", 0, max_output_tokens=16)

    def test_paid_model_error_names_the_wordpi_service_key_source(self):
        detail = json.dumps({"error": {"message": "Gemini 3.8 Flash is a paid model", "code": "upgrade_required"}}).encode()
        error = urllib.error.HTTPError("https://freemodel.in/v1/chat/completions", 403, "Forbidden", {}, BytesIO(detail))
        with patch.object(billing, "enabled", return_value=True), patch.object(
            billing, "request_context", return_value=("user-id", "job-id")
        ), patch.object(billing, "shared_freemodel_key", return_value="service-test-key"), patch(
            "urllib.request.urlopen", side_effect=error
        ):
            with self.assertRaisesRegex(RuntimeError, "WordPI server configuration.*does not have access"):
                llm._request_freemodel("Say OK", "Reply only OK", 0, max_output_tokens=16)


if __name__ == "__main__":
    unittest.main()
