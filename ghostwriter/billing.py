"""Optional prepaid Naira wallet and FreeModel request metering for WordPI."""
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen
import uuid


DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DB_PATH = DATA_DIR / "billing.sqlite3"
SESSION_SECRET_PATH = DATA_DIR / "billing_session.secret"
PLAN_UNITS_PER_PACK = 30_000_000
PLAN_UNITS_PER_PI = 1_000
RETAIL_USD_PER_PACK = Decimal("11")
MIN_TOPUP_NGN = 1_000
SUPPORTED_MODEL_DEFAULT = "gemini-3.8-flash"
_session_user = ContextVar("wordpi_billing_user", default=None)
_session_job = ContextVar("wordpi_billing_job", default=None)


def _decimal_env(name, default):
    try:
        value = Decimal(os.getenv(name, str(default)))
        return value if value > 0 else Decimal(str(default))
    except Exception:
        return Decimal(str(default))


def usd_ngn_rate():
    return _decimal_env("WORDPI_USD_NGN_RATE", "1397.46")


def price_per_plan_unit():
    return usd_ngn_rate() * RETAIL_USD_PER_PACK / Decimal(PLAN_UNITS_PER_PACK)


def pi_for_plan_units(units):
    return Decimal(max(0, int(units or 0))) / Decimal(PLAN_UNITS_PER_PI)


def ngn_per_pi():
    return price_per_plan_unit() * Decimal(PLAN_UNITS_PER_PI)


def units_for_ngn(amount_ngn):
    return int((Decimal(amount_ngn) / price_per_plan_unit()).to_integral_value(rounding=ROUND_FLOOR))


def enabled():
    return (
        os.getenv("WORDPI_BILLING_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")
        and bool(os.getenv("KORAPAY_SECRET_KEY", "").strip())
        and bool(shared_freemodel_key())
    )


def shared_freemodel_key():
    """Return the server-owned provider key used for wallet-metered calls."""
    return os.getenv("WORDPI_FREEMODEL_API_KEY", "").strip()


def supported_model():
    return os.getenv("WORDPI_BILLING_MODEL", SUPPORTED_MODEL_DEFAULT).strip()


def model_supported(model):
    return str(model or "").strip().lower() == supported_model().lower()


def public_status():
    is_enabled = enabled()
    return {
        "enabled": is_enabled,
        "currency": "NGN",
        "minimum_topup_ngn": MIN_TOPUP_NGN,
        "ngn_per_pi": float(ngn_per_pi()),
        "message": "Wallet and checkout are ready." if is_enabled else
            "Wallet top-ups are not available yet. Local rewrites still work.",
    }


def _connect():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH, timeout=20)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=20000")
    connection.execute("PRAGMA journal_mode=WAL")
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS wallets (
            user_id TEXT PRIMARY KEY,
            balance_units INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS payments (
            reference TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            amount_ngn INTEGER NOT NULL,
            status TEXT NOT NULL,
            created_at REAL NOT NULL,
            credited_at REAL
        );
        CREATE TABLE IF NOT EXISTS wallet_ledger (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            job_id TEXT,
            kind TEXT NOT NULL,
            delta_units INTEGER NOT NULL,
            reference TEXT UNIQUE,
            model TEXT,
            input_tokens INTEGER,
            output_tokens INTEGER,
            reasoning_tokens INTEGER,
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS reservations (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            job_id TEXT,
            model TEXT NOT NULL,
            reserved_units INTEGER NOT NULL,
            settled_units INTEGER,
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS job_owners (
            job_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS wallet_ledger_user_time ON wallet_ledger(user_id, created_at);
        CREATE INDEX IF NOT EXISTS wallet_ledger_job ON wallet_ledger(job_id);
    """)
    try:
        os.chmod(DB_PATH, 0o600)
    except OSError:
        pass
    return connection


def _secret():
    configured = os.getenv("WORDPI_SESSION_SECRET", "").strip()
    if configured:
        return configured.encode("utf8")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        value = SESSION_SECRET_PATH.read_bytes()
    except FileNotFoundError:
        value = secrets.token_bytes(48)
        try:
            fd = os.open(SESSION_SECRET_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(value)
                handle.flush()
                os.fsync(handle.fileno())
        except FileExistsError:
            value = SESSION_SECRET_PATH.read_bytes()
    return value


def _sign(user_id):
    signature = hmac.new(_secret(), user_id.encode("ascii"), hashlib.sha256).hexdigest()
    return user_id + "." + signature


def _unsign(value):
    if not value or "." not in value:
        return None
    user_id, signature = value.rsplit(".", 1)
    if len(user_id) != 48 or not hmac.compare_digest(_sign(user_id).rsplit(".", 1)[1], signature):
        return None
    return user_id


def session_user(request, *, create=False):
    user_id = _unsign(request.cookies.get("wordpi_wallet_session", ""))
    if user_id:
        with _connect() as connection:
            exists = connection.execute("SELECT 1 FROM wallets WHERE user_id=?", (user_id,)).fetchone()
        if exists:
            return user_id, False
    if not create:
        return None, False
    user_id = secrets.token_hex(24)
    with _connect() as connection:
        connection.execute(
            "INSERT INTO wallets(user_id, balance_units, created_at) VALUES (?, 0, ?)",
            (user_id, time.time()),
        )
    return user_id, True


def set_session_cookie(response, user_id, request):
    response.set_cookie(
        "wordpi_wallet_session", _sign(user_id), max_age=31_536_000,
        httponly=True, secure=request.url.scheme == "https", samesite="lax", path="/",
    )


def wallet(user_id):
    _release_stale_reservations(user_id)
    with _connect() as connection:
        row = connection.execute("SELECT balance_units FROM wallets WHERE user_id=?", (user_id,)).fetchone()
    units = int(row["balance_units"]) if row else 0
    return {
        "balance_units": units,
        "balance_pi": float(pi_for_plan_units(units)),
        "balance_ngn": float(Decimal(units) * price_per_plan_unit()),
    }


def _release_stale_reservations(user_id, *, age_seconds=600):
    cutoff = time.time() - age_seconds
    with _connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        rows = connection.execute(
            "SELECT id, job_id, model, reserved_units FROM reservations WHERE user_id=? AND settled_units IS NULL AND created_at<?",
            (user_id, cutoff),
        ).fetchall()
        for row in rows:
            connection.execute(
                "UPDATE wallets SET balance_units=balance_units+? WHERE user_id=?",
                (row["reserved_units"], user_id),
            )
            connection.execute("UPDATE reservations SET settled_units=0 WHERE id=?", (row["id"],))
            connection.execute(
                "INSERT OR IGNORE INTO wallet_ledger(id, user_id, job_id, kind, delta_units, reference, model, created_at) VALUES (?, ?, ?, 'release', ?, ?, ?, ?)",
                (uuid.uuid4().hex, user_id, row["job_id"], row["reserved_units"],
                 "stale:" + row["id"], row["model"], time.time()),
            )
        connection.commit()


def _korapay_request(path, *, payload=None, method="GET"):
    secret = os.getenv("KORAPAY_SECRET_KEY", "").strip()
    if not secret:
        raise RuntimeError("Korapay checkout is not configured on this server.")
    body = json.dumps(payload).encode("utf8") if payload is not None else None
    request = Request(
        "https://api.korapay.com/merchant/api/v1" + path,
        data=body,
        headers={
            "Authorization": "Bearer " + secret,
            "Content-Type": "application/json",
            "User-Agent": "WordPI/1.0",
        },
        method=method,
    )
    try:
        with urlopen(request, timeout=25) as response:
            return json.loads(response.read().decode("utf8"))
    except HTTPError as exc:
        try:
            response_body = exc.read(2048).decode("utf8", "replace")
        except Exception:
            response_body = ""
        provider_code = ""
        provider_message = ""
        try:
            error_data = json.loads(response_body)
        except (json.JSONDecodeError, TypeError):
            error_data = None
        if isinstance(error_data, dict):
            provider_code = str(error_data.get("code", ""))[:80]
            provider_message = str(error_data.get("message", ""))[:200]
        else:
            edge_code = re.search(r"\berror code:\s*(\d+)\b", response_body, re.IGNORECASE)
            if edge_code:
                provider_code = "edge " + edge_code.group(1)
        details = f" (HTTP {exc.code}"
        if provider_code:
            details += f", {provider_code}"
        details += ")"
        if provider_message:
            details += f": {provider_message}"
        raise RuntimeError("Korapay rejected this request" + details + ".") from exc
    except (URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError("Could not reach Korapay. Please retry in a moment.") from exc


def initialize_payment(user_id, amount_ngn, email, redirect_url, notification_url):
    if amount_ngn < MIN_TOPUP_NGN or amount_ngn > 2_000_000:
        raise ValueError("Choose a top-up between ₦1,000 and ₦2,000,000.")
    if not email or len(email) > 254 or "@" not in email:
        raise ValueError("Enter a valid email address for the payment receipt.")
    reference = "wordpi_" + uuid.uuid4().hex
    with _connect() as connection:
        connection.execute(
            "INSERT INTO payments(reference, user_id, amount_ngn, status, created_at) VALUES (?, ?, ?, 'initializing', ?)",
            (reference, user_id, amount_ngn, time.time()),
        )
    try:
        result = _korapay_request("/charges/initialize", method="POST", payload={
            "amount": amount_ngn,
            "currency": "NGN",
            "reference": reference,
            "redirect_url": redirect_url,
            "notification_url": notification_url,
            "merchant_bears_cost": True,
            "narration": "WordPI rewrite wallet top-up",
            "metadata": {"product": "WordPI rewrite wallet"},
            "customer": {"email": email},
        })
        data = result.get("data") if isinstance(result, dict) else None
        if not result.get("status") or not isinstance(data, dict) or not data.get("checkout_url"):
            raise RuntimeError("Korapay did not return a checkout link.")
        with _connect() as connection:
            connection.execute("UPDATE payments SET status='pending' WHERE reference=?", (reference,))
        return {"reference": reference, "authorization_url": data["checkout_url"]}
    except Exception:
        with _connect() as connection:
            connection.execute("UPDATE payments SET status='failed' WHERE reference=?", (reference,))
        raise


def verify_and_credit(reference):
    if not reference or len(reference) > 128:
        raise ValueError("Invalid payment reference.")
    with _connect() as connection:
        payment = connection.execute("SELECT * FROM payments WHERE reference=?", (reference,)).fetchone()
    if not payment:
        raise ValueError("This payment reference is not recognized by WordPI.")
    result = _korapay_request("/charges/" + quote(reference, safe=""))
    data = result.get("data", {}) if isinstance(result, dict) else {}
    if (not result.get("status") or data.get("status") != "success"
            or str(data.get("currency", "")).upper() != "NGN"):
        raise ValueError("Korapay has not confirmed a successful Naira payment.")
    try:
        verified_amount = Decimal(str(data.get("amount")))
    except Exception:
        verified_amount = Decimal("-1")
    if verified_amount != Decimal(int(payment["amount_ngn"])):
        raise ValueError("The confirmed payment amount does not match this top-up.")
    units = units_for_ngn(payment["amount_ngn"])
    now = time.time()
    with _connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        current = connection.execute("SELECT status FROM payments WHERE reference=?", (reference,)).fetchone()
        if current and current["status"] == "success":
            row = connection.execute("SELECT balance_units FROM wallets WHERE user_id=?", (payment["user_id"],)).fetchone()
            connection.commit()
            return {"credited": False, "units": units, "wallet": int(row["balance_units"]) if row else 0}
        connection.execute(
            "UPDATE wallets SET balance_units=balance_units+? WHERE user_id=?", (units, payment["user_id"])
        )
        connection.execute(
            "INSERT INTO wallet_ledger(id, user_id, kind, delta_units, reference, created_at) VALUES (?, ?, 'topup', ?, ?, ?)",
            (uuid.uuid4().hex, payment["user_id"], units, "payment:" + reference, now),
        )
        connection.execute(
            "UPDATE payments SET status='success', credited_at=? WHERE reference=?", (now, reference)
        )
        row = connection.execute("SELECT balance_units FROM wallets WHERE user_id=?", (payment["user_id"],)).fetchone()
        connection.commit()
    return {"credited": True, "units": units, "wallet": int(row["balance_units"])}


def _korapay_json(value):
    if isinstance(value, dict):
        return "{" + ",".join(
            json.dumps(str(key), ensure_ascii=False) + ":" + _korapay_json(item)
            for key, item in value.items()
        ) + "}"
    if isinstance(value, list):
        return "[" + ",".join(_korapay_json(item) for item in value) + "]"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def verify_webhook(data, signature):
    secret = os.getenv("KORAPAY_SECRET_KEY", "").strip().encode("utf8")
    payload = _korapay_json(data).encode("utf8")
    expected = hmac.new(secret, payload, hashlib.sha256).hexdigest()
    return bool(secret and signature and hmac.compare_digest(expected, signature))


def calculate_plan_units(model, provider_usage):
    """Translate FreeModel's Gemini 3.8 Flash usage weights to plan-token units."""
    if not model_supported(model) or not isinstance(provider_usage, dict):
        return None
    def count(value):
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0
    input_tokens = count(provider_usage.get("prompt_tokens", provider_usage.get("input_tokens")))
    output_tokens = count(provider_usage.get("completion_tokens", provider_usage.get("output_tokens")))
    details = provider_usage.get("completion_tokens_details") or provider_usage.get("output_tokens_details") or {}
    reasoning_tokens = count(details.get("reasoning_tokens")) if isinstance(details, dict) else 0
    weighted = Decimal(input_tokens) + Decimal(output_tokens) * Decimal("5") + Decimal(reasoning_tokens) * Decimal("2.5")
    return int((weighted * Decimal("8.4")).to_integral_value(rounding=ROUND_CEILING))


def estimate_plan_units(model, input_chars, output_chars):
    if not model_supported(model):
        return None
    input_tokens = (Decimal(max(0, int(input_chars))) / Decimal("3.5")).to_integral_value(rounding=ROUND_CEILING)
    output_tokens = (Decimal(max(0, int(output_chars))) / Decimal("3.5")).to_integral_value(rounding=ROUND_CEILING)
    weighted = input_tokens + output_tokens * Decimal("5")
    return int((weighted * Decimal("8.4")).to_integral_value(rounding=ROUND_CEILING))


def request_context():
    return _session_user.get(), _session_job.get()


def job_owner(job_id):
    with _connect() as connection:
        row = connection.execute("SELECT user_id FROM job_owners WHERE job_id=?", (job_id,)).fetchone()
    return row["user_id"] if row else None


@contextmanager
def job_context(user_id, job_id):
    user_token = _session_user.set(user_id)
    job_token = _session_job.set(job_id)
    if user_id:
        with _connect() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO job_owners(job_id, user_id, created_at) VALUES (?, ?, ?)",
                (job_id, user_id, time.time()),
            )
    try:
        yield
    finally:
        _session_job.reset(job_token)
        _session_user.reset(user_token)


def reserve_request(user_id, job_id, model, input_chars, max_output_tokens):
    if not user_id:
        return None
    if not enabled() or not model_supported(model):
        raise RuntimeError("Prepaid wallet generation is available only with the configured FreeModel Gemini model.")
    _release_stale_reservations(user_id)
    input_bound = Decimal(max(0, int(input_chars))) / Decimal("2.5")
    output_bound = Decimal(max(0, int(max_output_tokens))) * Decimal("7.5")
    reserve_units = int(((input_bound + output_bound) * Decimal("8.4")).to_integral_value(rounding=ROUND_CEILING))
    reserve_units = max(1, reserve_units)
    reservation_id = uuid.uuid4().hex
    with _connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT balance_units FROM wallets WHERE user_id=?", (user_id,)).fetchone()
        balance = int(row["balance_units"]) if row else 0
        if balance < reserve_units:
            connection.rollback()
            raise RuntimeError(
                "Your WordPI wallet balance is too low to start this request. Add funds or use a shorter passage."
            )
        connection.execute("UPDATE wallets SET balance_units=balance_units-? WHERE user_id=?", (reserve_units, user_id))
        connection.execute(
            "INSERT INTO reservations(id, user_id, job_id, model, reserved_units, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (reservation_id, user_id, job_id, model, reserve_units, time.time()),
        )
        connection.execute(
            "INSERT INTO wallet_ledger(id, user_id, job_id, kind, delta_units, reference, model, created_at) VALUES (?, ?, ?, 'reserve', ?, ?, ?, ?)",
            (uuid.uuid4().hex, user_id, job_id, -reserve_units, "reserve:" + reservation_id, model, time.time()),
        )
        connection.commit()
    return reservation_id


def settle_request(reservation_id, provider_usage, *, response_received, estimated_units=None):
    if not reservation_id:
        return None
    with _connect() as connection:
        reservation = connection.execute("SELECT * FROM reservations WHERE id=?", (reservation_id,)).fetchone()
        if not reservation or reservation["settled_units"] is not None:
            return int(reservation["settled_units"]) if reservation and reservation["settled_units"] is not None else None
    actual = calculate_plan_units(reservation["model"], provider_usage)
    if actual is None and response_received:
        actual = int(estimated_units) if estimated_units is not None else int(reservation["reserved_units"])
    if actual is None:
        actual = 0
    reserve_units = int(reservation["reserved_units"])
    delta = reserve_units - actual
    with _connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("UPDATE wallets SET balance_units=balance_units+? WHERE user_id=?", (delta, reservation["user_id"]))
        connection.execute("UPDATE reservations SET settled_units=? WHERE id=?", (actual, reservation_id))
        connection.execute(
            "INSERT INTO wallet_ledger(id, user_id, job_id, kind, delta_units, reference, model, created_at) VALUES (?, ?, ?, 'release', ?, ?, ?, ?)",
            (uuid.uuid4().hex, reservation["user_id"], reservation["job_id"], reserve_units,
             "settle:" + reservation_id, reservation["model"], time.time()),
        )
        if actual:
            usage = provider_usage if isinstance(provider_usage, dict) else {}
            details = usage.get("completion_tokens_details") or usage.get("output_tokens_details") or {}
            connection.execute(
                "INSERT INTO wallet_ledger(id, user_id, job_id, kind, delta_units, reference, model, input_tokens, output_tokens, reasoning_tokens, created_at) VALUES (?, ?, ?, 'usage', ?, ?, ?, ?, ?, ?, ?)",
                (uuid.uuid4().hex, reservation["user_id"], reservation["job_id"], -actual,
                 "usage:" + reservation_id, reservation["model"],
                 usage.get("prompt_tokens", usage.get("input_tokens")),
                 usage.get("completion_tokens", usage.get("output_tokens")),
                 details.get("reasoning_tokens") if isinstance(details, dict) else None, time.time()),
            )
        connection.commit()
    return actual


def recent_ledger(user_id, limit=30):
    with _connect() as connection:
        rows = connection.execute(
            "SELECT kind, delta_units, created_at, job_id FROM wallet_ledger WHERE user_id=? AND kind IN ('topup', 'usage') ORDER BY created_at DESC LIMIT ?",
            (user_id, limit),
        ).fetchall()
    return [dict(row) for row in rows]
