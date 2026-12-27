import io
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient
from ghostwriter import config, llm, local_settings


class SettingsModelCatalogTests(unittest.TestCase):
    def test_freemodel_catalog_keeps_all_chat_model_families(self):
        from api import main

        payload = {
            "data": [
                {"id": "google/gemini-3.8-flash", "type": "chat"},
                {"id": "gpt-6-luna", "type": "chat"},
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


if __name__ == "__main__":
    unittest.main()
