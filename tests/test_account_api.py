import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from api.main import app
from ghostwriter import billing


class AccountApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_paths = billing.DATA_DIR, billing.DB_PATH, billing.SESSION_SECRET_PATH
        billing.DATA_DIR = Path(self.temp_dir.name) / "data"
        billing.DB_PATH = billing.DATA_DIR / "billing.sqlite3"
        billing.SESSION_SECRET_PATH = billing.DATA_DIR / "session.secret"
        self.environment = patch.dict(os.environ, {
            "WORDPI_BILLING_ENABLED": "true",
            "KORAPAY_SECRET_KEY": "test-secret",
            "WORDPI_FREEMODEL_API_KEY": "test-freemodel-key",
            "WORDPI_USD_NGN_RATE": "1397.46",
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_ANON_KEY": "test-supabase-anon-key",
        }, clear=False)
        self.environment.start()
        self.remote_users = {}

        def fake_signup(email, password):
            remote_id = "supabase:" + email
            self.remote_users[email] = (remote_id, password)
            return {"supabase_user_id": remote_id, "email": email, "has_session": True}

        def fake_signin(email, password):
            identity = self.remote_users.get(email)
            if not identity or identity[1] != password:
                raise billing.AccountAuthenticationFailed("Email or password was not recognized.")
            return {"supabase_user_id": identity[0], "email": email}

        self.signup_patch = patch.object(billing, "_supabase_signup", side_effect=fake_signup)
        self.signin_patch = patch.object(billing, "_supabase_signin", side_effect=fake_signin)
        self.signup_patch.start()
        self.signin_patch.start()

    def tearDown(self):
        self.signup_patch.stop()
        self.signin_patch.stop()
        self.environment.stop()
        billing.DATA_DIR, billing.DB_PATH, billing.SESSION_SECRET_PATH = self.original_paths
        self.temp_dir.cleanup()

    def test_account_links_existing_balance_and_restores_it_in_another_session(self):
        headers = {"Origin": "http://testserver"}
        original_browser = TestClient(app, base_url="http://testserver")
        status = original_browser.get("/billing/status")
        self.assertEqual(status.status_code, 200)
        wallet_cookie = original_browser.cookies.get("wordpi_wallet_session")
        user_id = billing._unsign(wallet_cookie)
        with billing._connect() as connection:
            connection.execute("UPDATE wallets SET balance_units=1951592 WHERE user_id=?", (user_id,))

        topup = original_browser.post(
            "/billing/topup", headers=headers,
            json={"amount_ngn": 1000, "email": "reader@example.com"},
        )
        self.assertEqual(topup.status_code, 401)

        registered = original_browser.post(
            "/account/register", headers=headers,
            json={"email": "reader@example.com", "password": "a secure passphrase"},
        )
        self.assertEqual(registered.status_code, 200, registered.text)
        account_id = registered.json()["account"]["account_id"]
        original_status = original_browser.get("/billing/status").json()
        self.assertEqual(original_status["account"]["account_id"], account_id)
        self.assertAlmostEqual(original_status["wallet"]["balance_pi"], 1951.592)

        new_browser = TestClient(app, base_url="http://testserver")
        signed_in = new_browser.post(
            "/account/login", headers=headers,
            json={"email": "reader@example.com", "password": "a secure passphrase"},
        )
        self.assertEqual(signed_in.status_code, 200, signed_in.text)
        restored = new_browser.get("/billing/status").json()
        self.assertEqual(restored["account"]["account_id"], account_id)
        self.assertAlmostEqual(restored["wallet"]["balance_pi"], 1951.592)

        signed_out = new_browser.post("/account/logout", headers=headers, json={})
        self.assertEqual(signed_out.status_code, 200)
        self.assertFalse(new_browser.get("/billing/status").json()["account"]["authenticated"])

    def test_target_account_can_refill_its_test_wallet_without_payment(self):
        client = TestClient(app, base_url="http://testserver")
        headers = {"Origin": "http://testserver"}
        client.get("/billing/status")
        user_id = billing._unsign(client.cookies.get("wordpi_wallet_session"))
        registered = client.post(
            "/account/register", headers=headers,
            json={"email": "test-owner@example.com", "password": "a secure test passphrase"},
        )
        self.assertEqual(registered.status_code, 200, registered.text)
        target_units = billing.units_for_ngn(10_000)
        billing.configure_daily_refill(user_id, target_units)
        with billing._connect() as connection:
            connection.execute("UPDATE wallets SET balance_units=1971 WHERE user_id=?", (user_id,))
        with patch.dict(os.environ, {
            "WORDPI_TEST_REFILL_ENABLED": "true",
            "WORDPI_TEST_REFILL_EMAIL": "test-owner@example.com",
            "WORDPI_TEST_REFILL_NGN": "10000",
        }):
            status = client.get("/billing/status").json()
            self.assertTrue(status["test_refill_enabled"])
            self.assertEqual(status["test_refill_ngn"], 10_000.0)
            response = client.post(
                "/billing/test-refill", headers=headers, json={},
            )
            repeat = client.post("/billing/test-refill", headers=headers, json={})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["added_units"], target_units - 1971)
        self.assertEqual(response.json()["target_units"], target_units)
        self.assertEqual(response.json()["target_ngn"], 10_000.0)
        self.assertEqual(response.json()["wallet"]["balance_units"], target_units)
        self.assertAlmostEqual(response.json()["wallet"]["balance_ngn"], 10_000, places=2)
        self.assertFalse(repeat.json()["refilled"])

    def test_other_accounts_cannot_use_the_test_refill(self):
        client = TestClient(app, base_url="http://testserver")
        headers = {"Origin": "http://testserver"}
        client.get("/billing/status")
        user_id = billing._unsign(client.cookies.get("wordpi_wallet_session"))
        client.post(
            "/account/register", headers=headers,
            json={"email": "other@example.com", "password": "a secure test passphrase"},
        )
        billing.configure_daily_refill(user_id, billing.units_for_ngn(10_000))
        with patch.dict(os.environ, {
            "WORDPI_TEST_REFILL_ENABLED": "true",
            "WORDPI_TEST_REFILL_EMAIL": "test-owner@example.com",
            "WORDPI_TEST_REFILL_NGN": "10000",
        }):
            status = client.get("/billing/status").json()
            response = client.post("/billing/test-refill", headers=headers, json={})
        self.assertFalse(status["test_refill_enabled"])
        self.assertEqual(response.status_code, 403)


if __name__ == "__main__":
    unittest.main()
