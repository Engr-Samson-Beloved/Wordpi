import os
from io import BytesIO
from pathlib import Path
import tempfile
import time
import unittest
from types import SimpleNamespace
from urllib.error import HTTPError
from unittest.mock import patch

from ghostwriter import billing, config, llm, usage


class BillingTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.original_paths = billing.DATA_DIR, billing.DB_PATH, billing.SESSION_SECRET_PATH
        billing.DATA_DIR = self.root / "data"
        billing.DB_PATH = billing.DATA_DIR / "billing.sqlite3"
        billing.SESSION_SECRET_PATH = billing.DATA_DIR / "session.secret"
        self.environment = patch.dict(os.environ, {
            "WORDPI_BILLING_ENABLED": "true",
            "KORAPAY_SECRET_KEY": "test-secret",
            "WORDPI_FREEMODEL_API_KEY": "test-freemodel-key",
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_ANON_KEY": "test-supabase-anon-key",
            "WORDPI_USD_NGN_RATE": "1397.46",
            "WORDPI_BILLING_MODEL": "gemini-3.8-flash",
        }, clear=False)
        self.environment.start()
        self.remote_users = {}

        def fake_signup(email, password):
            if email in self.remote_users:
                raise billing.AccountEmailTaken("An account already uses that email address. Sign in instead.")
            remote_id = "supabase:" + email
            self.remote_users[email] = (remote_id, password)
            return {"supabase_user_id": remote_id, "email": email, "has_session": True}

        def fake_signin(email, password):
            identity = self.remote_users.get(email)
            if not identity or identity[1] != password:
                raise billing.AccountAuthenticationFailed("Email or password was not recognized.")
            return {"supabase_user_id": identity[0], "email": email}

        self.supabase_signup_patch = patch.object(billing, "_supabase_signup", side_effect=fake_signup)
        self.supabase_signin_patch = patch.object(billing, "_supabase_signin", side_effect=fake_signin)
        self.supabase_signup_patch.start()
        self.supabase_signin_patch.start()
        with billing._connect() as connection:
            connection.execute(
                "INSERT INTO wallets(user_id, balance_units, created_at) VALUES (?, 1000000, 0)",
                ("a" * 48,),
            )

    def tearDown(self):
        self.supabase_signup_patch.stop()
        self.supabase_signin_patch.stop()
        self.environment.stop()
        billing.DATA_DIR, billing.DB_PATH, billing.SESSION_SECRET_PATH = self.original_paths
        self.temp_dir.cleanup()

    def test_retail_conversion_and_model_weighted_usage(self):
        one_thousand = billing.units_for_ngn(1000)
        ten_thousand = billing.units_for_ngn(10_000)
        self.assertGreater(one_thousand, 1_900_000)
        self.assertLess(one_thousand, 2_000_000)
        self.assertLessEqual(abs(ten_thousand - one_thousand * 10), 10)
        self.assertAlmostEqual(float(billing.pi_for_plan_units(1951592)), 1951.592)
        self.assertAlmostEqual(float(billing.ngn_per_pi()), 0.512402)
        self.assertEqual(billing.calculate_plan_units("gemini-3.8-flash", {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "completion_tokens_details": {"reasoning_tokens": 10},
        }), 320)
        self.assertIsNone(billing.calculate_plan_units("some-other-model", {"prompt_tokens": 100}))

    def test_wordpi_model_choices_use_their_wallet_multipliers(self):
        usage_report = {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "completion_tokens_details": {"reasoning_tokens": 10},
        }
        self.assertEqual(billing.calculate_plan_units("gpt-6-luna", usage_report), 160)
        self.assertEqual(billing.calculate_plan_units("gemini-4-carbon", usage_report), 320)
        self.assertEqual(billing.calculate_plan_units("gemini-3.8-flash", usage_report), 320)
        self.assertEqual(
            {model["id"] for model in billing.rewrite_model_options()},
            {"gpt-6-luna", "gemini-3.8-flash"},
        )
        self.assertEqual(
            {model["label"] for model in billing.rewrite_model_options()},
            {"Low burn", "High burn"},
        )
        self.assertEqual(billing.default_rewrite_model(), "gpt-6-luna")
        self.assertFalse(billing.model_supported("grok-4.7"))
        self.assertEqual(billing.estimate_plan_units("gpt-6-luna", 350, 350), 200)
        self.assertEqual(billing.estimate_plan_units("gemini-3.8-flash", 350, 350), 400)

    def test_10k_naira_wallet_can_reserve_luna_and_reports_max_model_reserve(self):
        user_id = "a" * 48
        wallet_target = billing.units_for_ngn(10_000)
        with billing._connect() as connection:
            connection.execute("UPDATE wallets SET balance_units=? WHERE user_id=?", (wallet_target, user_id))
        output_budget = config.output_budget(60)
        self.assertEqual(output_budget, 2048)
        reservation = billing.reserve_request(user_id, "naira-wallet-luna", "gpt-6-luna", 12_000, output_budget)
        self.assertEqual(billing.wallet(user_id)["balance_units"], wallet_target - 6_253)
        self.assertEqual(billing.wallet(user_id)["reserved_units"], 6_253)
        billing.settle_request(
            reservation, {"prompt_tokens": 100, "completion_tokens": 50}, response_received=True
        )
        self.assertEqual(billing.wallet(user_id)["balance_units"], wallet_target - 150)
        self.assertEqual(billing.wallet(user_id)["reserved_units"], 0)
        with billing._connect() as connection:
            connection.execute("UPDATE wallets SET balance_units=10000 WHERE user_id=?", (user_id,))
        with self.assertRaisesRegex(RuntimeError, "safety reserve of 13,088 PI tokens"):
            billing.reserve_request(user_id, "small-grant-max", "gemini-4-carbon", 1000, 4096)

    def test_gemini_flash_reserve_uses_the_two_times_wallet_rate(self):
        user_id = "a" * 48
        with billing._connect() as connection:
            connection.execute("UPDATE wallets SET balance_units=10000 WHERE user_id=?", (user_id,))
        with self.assertRaisesRegex(RuntimeError, "safety reserve of 11,152 PI tokens") as error:
            billing.reserve_request(user_id, "small-grant-flash", "gemini-3.8-flash", 10_850, 824)
        self.assertIn("request was not sent and no PI tokens were deducted", str(error.exception))
        self.assertEqual(billing.wallet(user_id)["balance_units"], 10_000)
        self.assertEqual(billing.wallet(user_id)["reserved_units"], 0)

    def test_selected_freemodel_model_is_scoped_to_the_rewrite_job(self):
        self.assertEqual(billing.request_model("gemini-3.8-flash"), "gemini-3.8-flash")
        with billing.job_context("a" * 48, "model-choice-job", "gpt-6-luna"):
            self.assertEqual(billing.request_model("gemini-3.8-flash"), "gpt-6-luna")
        self.assertEqual(billing.request_model("gemini-3.8-flash"), "gemini-3.8-flash")

    def test_customer_status_contains_only_wordpi_currency_details(self):
        status = billing.public_status()
        self.assertIn("ngn_per_pi", status)
        self.assertNotIn("model", status)
        self.assertNotIn("plan_units_per_pi", status)
        self.assertNotIn("units_per_pack", status)

    def test_supabase_auth_uses_project_url_and_public_key(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b'{"id":"user-1"}'

        with patch.object(billing, "urlopen", return_value=Response()) as open_request:
            self.assertEqual(billing._supabase_auth_request("/signup", {"email": "a@example.com"}), {"id": "user-1"})
        request = open_request.call_args.args[0]
        self.assertEqual(request.full_url, "https://example.supabase.co/auth/v1/signup")
        self.assertEqual(request.get_header("Apikey"), "test-supabase-anon-key")

    def test_register_links_existing_wallet_and_never_stores_plaintext_password(self):
        user_id = "a" * 48
        before = billing.wallet(user_id)
        registered = billing.register_account(user_id, "Reader@Example.com", "a secure passphrase")
        after = billing.wallet(user_id)
        self.assertEqual(after, before)
        self.assertEqual(registered["account"]["email"], "reader@example.com")
        self.assertRegex(registered["account"]["account_id"], r"^WP-[A-F0-9]{16}$")
        with billing._connect() as connection:
            row = connection.execute(
                "SELECT password_hash, supabase_user_id FROM accounts WHERE user_id=?", (user_id,)
            ).fetchone()
        self.assertEqual(row["password_hash"], "")
        self.assertEqual(row["supabase_user_id"], "supabase:reader@example.com")

    def test_account_session_resolves_same_wallet_after_login_and_revocation(self):
        user_id = "a" * 48
        registered = billing.register_account(user_id, "reader@example.com", "a secure passphrase")
        account_cookie = billing.ACCOUNT_SESSION_COOKIE
        browser = SimpleNamespace(cookies={account_cookie: registered["token"]})
        self.assertEqual(billing.session_user(browser), (user_id, False))
        signed_in = billing.login_account("READER@example.com", "a secure passphrase", remote_key="127.0.0.1")
        new_browser = SimpleNamespace(cookies={account_cookie: signed_in["token"]})
        self.assertEqual(billing.session_user(new_browser), (user_id, False))
        self.assertEqual(billing.wallet(user_id)["balance_units"], 1_000_000)
        billing.revoke_account_session(signed_in["token"])
        self.assertEqual(billing.session_user(new_browser), (None, False))

    def test_existing_account_email_cannot_be_registered_twice(self):
        billing.register_account("a" * 48, "reader@example.com", "a secure passphrase")
        with billing._connect() as connection:
            connection.execute(
                "INSERT INTO wallets(user_id, balance_units, created_at) VALUES (?, 0, 0)",
                ("b" * 48,),
            )
        with self.assertRaises(billing.AccountEmailTaken):
            billing.register_account("b" * 48, "READER@example.com", "another secure passphrase")

    def test_login_does_not_overwrite_a_different_wallet_with_pi(self):
        with billing._connect() as connection:
            connection.execute(
                "INSERT INTO wallets(user_id, balance_units, created_at) VALUES (?, 5000, 0)",
                ("b" * 48,),
            )
        billing.register_account("a" * 48, "reader@example.com", "a secure passphrase")
        with self.assertRaises(billing.AccountWalletConflict):
            billing.login_account(
                "reader@example.com", "a secure passphrase", remote_key="127.0.0.1",
                current_wallet_id="b" * 48,
            )
        self.assertEqual(billing.wallet("b" * 48)["balance_units"], 5000)

    def test_signup_waiting_for_email_confirmation_keeps_wallet_linked_without_a_session(self):
        with patch.object(billing, "_supabase_signup", return_value={
            "supabase_user_id": "supabase:pending@example.com",
            "email": "pending@example.com",
            "has_session": False,
        }):
            result = billing.register_account("a" * 48, "pending@example.com", "a secure passphrase")
        self.assertIsNone(result["token"])
        self.assertTrue(result["account"]["pending_confirmation"])
        self.assertEqual(billing.wallet("a" * 48)["balance_units"], 1_000_000)

    def test_daily_refill_only_applies_to_configured_wallet_and_does_not_stack(self):
        target_user = "a" * 48
        other_user = "b" * 48
        with billing._connect() as connection:
            connection.execute("UPDATE wallets SET balance_units=0 WHERE user_id=?", (target_user,))
            connection.execute(
                "INSERT INTO wallets(user_id, balance_units, created_at) VALUES (?, 2500, 0)",
                (other_user,),
            )
        billing.configure_daily_refill(target_user, 10_000, starts_at=time.time() - 1)
        self.assertEqual(billing.wallet(target_user)["balance_units"], 10_000)
        self.assertEqual(billing.wallet(other_user)["balance_units"], 2500)

        with billing._connect() as connection:
            connection.execute("UPDATE wallets SET balance_units=4000 WHERE user_id=?", (target_user,))
        billing.configure_daily_refill(target_user, 10_000, starts_at=time.time() - 1)
        self.assertEqual(billing.wallet(target_user)["balance_units"], 10_000)
        with billing._connect() as connection:
            refill = connection.execute(
                "SELECT delta_units FROM wallet_ledger WHERE user_id=? AND kind='refill' ORDER BY created_at DESC LIMIT 1",
                (target_user,),
            ).fetchone()
        self.assertEqual(refill["delta_units"], 6000)
        self.assertEqual(billing.daily_refill_status(target_user)["tokens"], 10_000)

    def test_due_daily_refill_waits_for_active_rewrite_to_settle(self):
        user_id = "a" * 48
        with billing._connect() as connection:
            connection.execute("UPDATE wallets SET balance_units=10000 WHERE user_id=?", (user_id,))
        billing.configure_daily_refill(user_id, 10_000, starts_at=time.time() + 0.03)
        reservation = billing.reserve_request(user_id, "daily-refill-job", "gpt-6-luna", 0, 1000)
        time.sleep(0.04)
        self.assertEqual(billing.wallet(user_id)["balance_units"], 8900)
        self.assertEqual(billing.daily_refill_status(user_id)["next_refill_at"] < time.time(), True)
        charged = billing.settle_request(
            reservation, {"prompt_tokens": 600, "completion_tokens": 400}, response_received=True
        )
        self.assertEqual(charged, 1000)
        self.assertEqual(billing.wallet(user_id)["balance_units"], 10_000)

    def test_korapay_requests_identify_wordpi_to_avoid_edge_filter(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b'{"status":true}'

        with patch.object(billing, "urlopen", return_value=Response()) as open_request:
            billing._korapay_request("/diagnostic")
        request = open_request.call_args.args[0]
        self.assertEqual(request.get_header("User-agent"), "WordPI/1.0")

    def test_korapay_edge_filter_error_is_actionable(self):
        blocked = HTTPError(
            "https://api.korapay.com", 403, "Forbidden", {}, BytesIO(b"error code: 1010")
        )
        with patch.object(billing, "urlopen", side_effect=blocked):
            with self.assertRaisesRegex(RuntimeError, r"HTTP 403, edge 1010"):
                billing._korapay_request("/diagnostic")

    def test_request_reservation_settles_to_actual_usage(self):
        user_id = "a" * 48
        initial = billing.wallet(user_id)["balance_units"]
        reservation = billing.reserve_request(user_id, "job-1", "gemini-3.8-flash", 1000, 1024)
        after_reservation = billing.wallet(user_id)["balance_units"]
        self.assertLess(after_reservation, initial)
        charged = billing.settle_request(reservation, {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "completion_tokens_details": {"reasoning_tokens": 10},
        }, response_received=True)
        self.assertEqual(charged, 320)
        self.assertEqual(billing.wallet(user_id)["balance_units"], initial - 320)

    def test_empty_provider_response_releases_wallet_reservation(self):
        user_id = "a" * 48
        initial = billing.wallet(user_id)["balance_units"]
        usage_path = usage._PATH
        usage._PATH = self.root / "usage.jsonl"
        try:
            with patch.object(llm.config, "LLM_PROVIDER", "freemodel"), \
                    patch.object(llm.config, "FREEMODEL_MODEL", "gemini-3.8-flash"), \
                    patch.object(llm.config, "FREEMODEL_INPUT_CHAR_LIMIT", 16_000), \
                    patch.object(llm.config, "FREEMODEL_OUTPUT_LIMIT", 4096), \
                    patch.object(llm, "_request_freemodel", return_value={
                        "choices": [{"message": {"content": ""}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 100, "completion_tokens": 0, "total_tokens": 100},
                    }):
                with billing.job_context(user_id, "empty-job"):
                    with self.assertRaisesRegex(RuntimeError, "empty response"):
                        llm._ask_freemodel("draft", "voice guide", 0.4, max_output_tokens=1024)
            self.assertEqual(billing.wallet(user_id)["balance_units"], initial)
        finally:
            usage._PATH = usage_path

    def test_wallet_rewrite_uses_selected_freemodel_and_deducts_its_actual_units(self):
        user_id = "a" * 48
        initial = billing.wallet(user_id)["balance_units"]
        usage_path = usage._PATH
        usage._PATH = self.root / "usage-selected-model.jsonl"
        provider_result = {
            "choices": [{"message": {"content": "A fresh rewrite."}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50},
        }
        try:
            with billing.job_context(user_id, "selected-model-job", "gpt-6-luna"), \
                    patch.object(llm, "_request_freemodel", return_value=provider_result) as request:
                result = llm._ask_freemodel("draft", "voice guide", 0.4, max_output_tokens=256)
            self.assertEqual(result, "A fresh rewrite.")
            self.assertEqual(request.call_args.kwargs["model"], "gpt-6-luna")
            self.assertEqual(billing.wallet(user_id)["balance_units"], initial - 150)
        finally:
            usage._PATH = usage_path

    def test_exhausted_freemodel_overload_retries_refund_the_wallet_reservation(self):
        user_id = "a" * 48
        initial = billing.wallet(user_id)["balance_units"]
        usage_path = usage._PATH
        usage._PATH = self.root / "usage-overloaded.jsonl"
        try:
            with billing.job_context(user_id, "overload-job", "gpt-6-luna"), \
                    patch.object(llm, "_request_freemodel", side_effect=(
                        llm.FreeModelTransientError("HTTP 503 empty_answer")
                    )) as request, patch.object(llm.time, "sleep"):
                with self.assertRaisesRegex(RuntimeError, "No PI tokens were charged"):
                    llm._ask_freemodel("draft", "guide", 0.4, max_output_tokens=256)
            self.assertEqual(request.call_count, 3)
            self.assertEqual(billing.wallet(user_id)["balance_units"], initial)
        finally:
            usage._PATH = usage_path

    def test_truncated_freemodel_output_refunds_the_reservation(self):
        user_id = "a" * 48
        initial = billing.wallet(user_id)["balance_units"]
        usage_path = usage._PATH
        usage._PATH = self.root / "usage-truncated.jsonl"
        payload = {
            "choices": [{"message": {"content": "Only four words returned."}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 2939, "completion_tokens": 1287, "total_tokens": 4226},
        }
        try:
            with patch.object(config, "LLM_PROVIDER", "freemodel"), \
                    billing.job_context(user_id, "truncated-job", "gpt-6-luna"), \
                    patch.object(llm, "_request_freemodel", return_value=payload):
                with self.assertRaisesRegex(RuntimeError, "not charged"):
                    llm._ask_freemodel("draft", "guide", 0.4, max_output_tokens=2048)
            self.assertEqual(billing.wallet(user_id)["balance_units"], initial)
            entry = __import__("json").loads(usage._PATH.read_text())
            self.assertEqual(entry["wallet_charged_units"], 0)
            self.assertEqual(entry["status"], "error")
        finally:
            usage._PATH = usage_path

    def test_successful_payment_is_credited_once(self):
        user_id = "a" * 48
        amount_ngn = 1000
        with billing._connect() as connection:
            connection.execute(
                "INSERT INTO payments(reference, user_id, amount_ngn, status, created_at) VALUES ('ref-1', ?, ?, 'pending', 0)",
                (user_id, amount_ngn),
            )
        verified = {"status": True, "data": {"status": "success", "currency": "NGN", "amount": f"{amount_ngn}.00"}}
        with patch.object(billing, "_korapay_request", return_value=verified):
            first = billing.verify_and_credit("ref-1")
            second = billing.verify_and_credit("ref-1")
        self.assertTrue(first["credited"])
        self.assertFalse(second["credited"])
        self.assertEqual(first["units"], billing.units_for_ngn(amount_ngn))
        self.assertEqual(billing.wallet(user_id)["balance_units"], 1_000_000 + first["units"])

    def test_korapay_webhook_signature_uses_the_data_object(self):
        data = {"reference": "ref-1", "amount": 1000.0, "currency": "NGN", "status": "success"}
        signature = billing.hmac.new(
            b"test-secret", billing._korapay_json(data).encode("utf8"), billing.hashlib.sha256
        ).hexdigest()
        self.assertTrue(billing.verify_webhook(data, signature))
        self.assertFalse(billing.verify_webhook({**data, "amount": 1001}, signature))


if __name__ == "__main__":
    unittest.main()
