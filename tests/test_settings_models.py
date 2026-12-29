import io
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from ghostwriter import config, llm, local_settings


class SettingsModelCatalogTests(unittest.TestCase):
    def test_freemodel_catalog_omits_grok_and_non_chat_models(self):
        from api import main

        payload = {
            "data": [
                {"id": "google/gemini-3.8-flash", "type": "chat"},
                {"id": "gpt-6-luna", "type": "chat"},
                {"id": "grok-4.7", "type": "chat"},
                {"id": "deepseek/deepseek-v4.1-flash", "type": "chat"},
                {"id": "qwen/qwen3", "type": "chat"},
                {"id": "text-embedding", "type": "embedding"},
            ]
        }
        response_body = io.BytesIO(json.dumps(payload).encode("utf-8"))
        with patch.object(main, "urlopen", return_value=response_body), patch.object(
            main.local_settings, "key_source", return_value="entered in settings"
        ):
            response = TestClient(main.app).post(
                "/settings/models",
                json={"provider": "freemodel", "api_key": "catalog-test-key"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {model["id"] for model in response.json()["models"]},
            {
                "google/gemini-3.8-flash",
                "gpt-6-luna",
                "deepseek/deepseek-v4.1-flash",
                "qwen/qwen3",
            },
        )

    def test_groq_catalog_returns_chat_models_but_omits_audio_models(self):
        from api import main

        payload = {
            "data": [
                {"id": "openai/gpt-oss-120b", "active": True},
                {"id": "llama-3.3-70b-versatile", "active": True},
                {"id": "whisper-large-v3", "active": True},
                {"id": "llama-retired", "active": False},
            ]
        }
        response_body = io.BytesIO(json.dumps(payload).encode("utf-8"))
        with patch.object(main, "urlopen", return_value=response_body) as provider_request:
            response = TestClient(main.app).post(
                "/settings/models",
                json={"provider": "groq", "api_key": "catalog-test-key"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {model["id"] for model in response.json()["models"]},
            {"openai/gpt-oss-120b", "llama-3.3-70b-versatile"},
        )
        sent_request = provider_request.call_args.args[0]
        self.assertEqual(sent_request.full_url, "https://api.groq.com/openai/v1/models")
        self.assertEqual(sent_request.get_header("Authorization"), "Bearer catalog-test-key")
        self.assertEqual(response.json()["key_source"], "entered in settings")

    def test_removing_saved_key_restores_environment_key(self):
        with TemporaryDirectory() as directory, patch.object(
            local_settings, "_PATH", Path(directory) / "settings.json"
        ), patch.object(
            local_settings,
            "_ENVIRONMENT_KEYS",
            {
                config.GEMINI_API_KEY: "environment-gemini-key",
                config.GEMINI_API_SECRET: "environment-gemini-secret",
                config.FREEMODEL_API_KEY: "",
            },
        ), patch.dict(
            os.environ,
            {
                config.GEMINI_API_KEY: "environment-gemini-key",
                config.GEMINI_API_SECRET: "environment-gemini-secret",
            },
            clear=False,
        ):
            local_settings.save({"gemini_api_key": "saved-local-key"})
            self.assertEqual(os.environ[config.GEMINI_API_KEY], "saved-local-key")
            self.assertEqual(os.environ[config.GEMINI_API_SECRET], "")
            self.assertEqual(llm._api_keys(), ["saved-local-key"])

            local_settings.save({"gemini_api_key": ""})

            self.assertEqual(os.environ[config.GEMINI_API_KEY], "environment-gemini-key")
            self.assertEqual(os.environ[config.GEMINI_API_SECRET], "environment-gemini-secret")
            self.assertEqual(llm._api_keys(), ["environment-gemini-secret", "environment-gemini-key"])
            self.assertEqual(local_settings.public_status()["gemini_key_source"], "environment")

    def test_saved_groq_key_is_applied_and_removal_restores_environment_key(self):
        with TemporaryDirectory() as directory, patch.object(
            local_settings, "_PATH", Path(directory) / "settings.json"
        ), patch.object(
            local_settings,
            "_ENVIRONMENT_KEYS",
            {config.GROQ_API_KEY: "environment-groq-key"},
        ), patch.dict(
            os.environ, {config.GROQ_API_KEY: "environment-groq-key"}, clear=False
        ):
            local_settings.save({"groq_api_key": "saved-groq-key"})
            self.assertEqual(os.environ[config.GROQ_API_KEY], "saved-groq-key")
            self.assertEqual(local_settings.public_status()["groq_key_source"], "saved locally")

            local_settings.save({"groq_api_key": ""})

            self.assertEqual(os.environ[config.GROQ_API_KEY], "environment-groq-key")
            self.assertEqual(local_settings.public_status()["groq_key_source"], "environment")


class GroqRequestTests(unittest.TestCase):
    def test_groq_rewrite_streams_gpt_oss_with_requested_settings(self):
        chunks = [
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="Rewritten "))]),
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="passage."))]),
            SimpleNamespace(choices=[]),
        ]
        create = unittest.mock.Mock(return_value=iter(chunks))
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        with patch.object(llm, "_get_groq_client", return_value=client), patch.object(
            config, "GROQ_MODEL", "openai/gpt-oss-120b"
        ), patch.object(config, "GROQ_REASONING_EFFORT", "medium"), patch.object(
            config, "GROQ_MAX_COMPLETION_TOKENS", 2048
        ):
            result = llm._ask_groq("Original passage", "Voice guide", 1.0)

        self.assertEqual(result, "Rewritten passage.")
        create.assert_called_once_with(
            model="openai/gpt-oss-120b",
            messages=[
                {"role": "system", "content": "Voice guide"},
                {"role": "user", "content": "Original passage"},
            ],
            temperature=1.0,
            top_p=1,
            max_completion_tokens=2048,
            stream=True,
            stop=None,
            reasoning_effort="medium",
        )

    def test_groq_connection_test_uses_the_pasted_key(self):
        from api import main

        chunks = [SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="OK"))])]
        create = unittest.mock.Mock(return_value=iter(chunks))
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        with patch("groq.Groq", return_value=client) as groq_client:
            response = TestClient(main.app).post(
                "/settings/test",
                json={
                    "provider": "groq",
                    "api_key": "pasted-groq-key",
                    "model": "openai/gpt-oss-120b",
                    "reasoning_effort": "medium",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["credential_source"], "entered in settings")
        self.assertIn("Connected to Groq", response.json()["message"])
        groq_client.assert_called_once_with(api_key="pasted-groq-key", timeout=25.0)
        self.assertEqual(create.call_args.kwargs["reasoning_effort"], "medium")
        self.assertTrue(create.call_args.kwargs["stream"])


if __name__ == "__main__":
    unittest.main()
