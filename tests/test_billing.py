import os
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from ghostwriter import billing, llm, usage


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
            "WORDPI_USD_NGN_RATE": "1397.46",
            "WORDPI_BILLING_MODEL": "gemini-3.8-flash",
        }, clear=False)
        self.environment.start()
        with billing._connect() as connection:
            connection.execute(
                "INSERT INTO wallets(user_id, balance_units, created_at) VALUES (?, 1000000, 0)",
                ("a" * 48,),
            )

    def tearDown(self):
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
        }), 3150)
        self.assertIsNone(billing.calculate_plan_units("some-other-model", {"prompt_tokens": 100}))

    def test_customer_status_contains_only_wordpi_currency_details(self):
        status = billing.public_status()
        self.assertIn("ngn_per_pi", status)
        self.assertNotIn("model", status)
        self.assertNotIn("plan_units_per_pi", status)
        self.assertNotIn("units_per_pack", status)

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
        self.assertEqual(charged, 3150)
        self.assertEqual(billing.wallet(user_id)["balance_units"], initial - 3150)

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
