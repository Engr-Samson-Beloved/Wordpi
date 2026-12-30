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
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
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
MODEL_PLAN_TOKEN_RATES = {
    "gpt-6-luna": (Decimal("1"), Decimal("1")),
    "gemini-3.8-flash": (Decimal("2"), Decimal("2")),
    "gemini-4-carbon": (Decimal("2"), Decimal("2")),
}
ACCOUNT_SESSION_COOKIE = "wordpi_account_session"
ACCOUNT_SESSION_TTL_SECONDS = 30 * 24 * 60 * 60
ACCOUNT_PASSWORD_MIN_LENGTH = 12
_session_user = ContextVar("wordpi_billing_user", default=None)
_session_job = ContextVar("wordpi_billing_job", default=None)
_session_model = ContextVar("wordpi_billing_model", default=None)
_postgres_schema_lock = threading.Lock()
_postgres_schema_ready = False


POSTGRES_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS wallets (
        user_id TEXT PRIMARY KEY,
        balance_units BIGINT NOT NULL DEFAULT 0,
        created_at DOUBLE PRECISION NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS payments (
        reference TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        amount_ngn BIGINT NOT NULL,
        status TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL,
        credited_at DOUBLE PRECISION
    )""",
    """CREATE TABLE IF NOT EXISTS wallet_ledger (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        job_id TEXT,
        kind TEXT NOT NULL,
        delta_units BIGINT NOT NULL,
        reference TEXT UNIQUE,
        model TEXT,
        input_tokens BIGINT,
        output_tokens BIGINT,
        reasoning_tokens BIGINT,
        created_at DOUBLE PRECISION NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS reservations (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        job_id TEXT,
        model TEXT NOT NULL,
        reserved_units BIGINT NOT NULL,
        settled_units BIGINT,
        created_at DOUBLE PRECISION NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS job_owners (
        job_id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS accounts (
        user_id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL UNIQUE,
        email TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL DEFAULT '',
        created_at DOUBLE PRECISION NOT NULL,
        supabase_user_id TEXT,
        email_confirmed INTEGER NOT NULL DEFAULT 1
    )""",
    """CREATE TABLE IF NOT EXISTS account_sessions (
        token_hash TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL,
        last_seen_at DOUBLE PRECISION NOT NULL,
        expires_at DOUBLE PRECISION NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS account_login_attempts (
        attempt_key TEXT PRIMARY KEY,
        failures INTEGER NOT NULL,
        window_started_at DOUBLE PRECISION NOT NULL,
        locked_until DOUBLE PRECISION NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS wallet_daily_allowances (
        user_id TEXT PRIMARY KEY,
        units BIGINT NOT NULL,
        interval_seconds BIGINT NOT NULL,
        next_refill_at DOUBLE PRECISION NOT NULL,
        active INTEGER NOT NULL DEFAULT 1,
        created_at DOUBLE PRECISION NOT NULL
    )""",
)

POSTGRES_INDEXES = (
    "CREATE INDEX IF NOT EXISTS wallet_ledger_user_time ON wallet_ledger(user_id, created_at)",
    "CREATE INDEX IF NOT EXISTS wallet_ledger_job ON wallet_ledger(job_id)",
    "CREATE INDEX IF NOT EXISTS account_sessions_user_time ON account_sessions(user_id, created_at)",
    "CREATE UNIQUE INDEX IF NOT EXISTS accounts_supabase_user_id ON accounts(supabase_user_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS accounts_email_casefold ON accounts(lower(email))",
)


class _PostgresConnection:
    """Small qmark-compatible adapter for the existing synchronous billing SQL."""

    def __init__(self, connection):
        self.connection = connection

    def execute(self, query, parameters=()):
        statement = str(query).strip()
        if statement.upper() == "BEGIN IMMEDIATE":
            if int(self.connection.info.transaction_status) == 0:
                return self.connection.execute("BEGIN")
            return None
        return self.connection.execute(statement.replace("?", "%s"), parameters or ())

    def commit(self):
        self.connection.commit()

    def rollback(self):
        self.connection.rollback()

    def close(self):
        self.connection.close()

    def __enter__(self):
        return self

    def __exit__(self, error_type, error, traceback):
        try:
            if error_type:
                self.connection.rollback()
            else:
                self.connection.commit()
        finally:
            self.connection.close()


def shared_database_configured():
    return bool(os.getenv("WORDPI_DATABASE_URL", "").strip())


def _postgres_connection_options(database_url):
    """Adapt Supabase's pooler URI for psycopg/libpq."""
    parsed = urlsplit(database_url)
    query = parse_qsl(parsed.query, keep_blank_values=True)
    transaction_pooler = any(
        key.lower() == "pgbouncer" and value.strip().lower() in ("true", "1", "yes")
        for key, value in query
    )
    filtered_query = [(key, value) for key, value in query if key.lower() != "pgbouncer"]
    connection_uri = urlunsplit((
        parsed.scheme,
        parsed.netloc,
        parsed.path,
        urlencode(filtered_query),
        parsed.fragment,
    ))
    options = {"connect_timeout": 10, "sslmode": "require"}
    if transaction_pooler:
        # Supabase's pgbouncer=true hint is not a libpq option. Remove it from
        # the URI and disable per-connection prepared statements for transaction mode.
        options["prepare_threshold"] = None
    return connection_uri, options


def _for_update(query):
    return query + " FOR UPDATE" if shared_database_configured() else query


class WalletInsufficientBalanceError(RuntimeError):
    """The wallet cannot cover a request's conservative preflight reserve."""


class AccountError(ValueError):
    """A safe account operation error that can be shown to the account owner."""


class AccountEmailTaken(AccountError):
    pass


class AccountAlreadyExists(AccountError):
    pass


class AccountAuthenticationFailed(AccountError):
    pass


class AccountWalletConflict(AccountError):
    pass


class AccountRateLimited(AccountError):
    pass


class AccountProviderUnavailable(AccountError):
    pass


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


def supabase_configured():
    project_url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    api_key = (os.getenv("SUPABASE_ANON_KEY", "").strip()
               or os.getenv("SUPABASE_PUBLISHABLE_KEY", "").strip())
    try:
        parsed = urlsplit(project_url)
        return bool(api_key and parsed.scheme in ("https", "http") and parsed.netloc)
    except ValueError:
        return False


def _supabase_auth_request(path, payload):
    if not supabase_configured():
        raise AccountProviderUnavailable(
            "Supabase account sign-in is not configured. Add SUPABASE_URL and either SUPABASE_ANON_KEY or SUPABASE_PUBLISHABLE_KEY to .env, then restart WordPI."
        )
    project_url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    api_key = (os.getenv("SUPABASE_ANON_KEY", "").strip()
               or os.getenv("SUPABASE_PUBLISHABLE_KEY", "").strip())
    request = Request(
        project_url + "/auth/v1" + path,
        data=json.dumps(payload).encode("utf8"),
        headers={
            "apikey": api_key,
            "Content-Type": "application/json",
            "User-Agent": "WordPI/1.0",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=20) as response:
            return json.loads(response.read().decode("utf8"))
    except HTTPError as error:
        try:
            body = error.read(4096).decode("utf8", "replace")
            data = json.loads(body)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            data = {}
        message = ""
        if isinstance(data, dict):
            message = str(data.get("msg") or data.get("message") or data.get("error_description") or "")
        if error.code in (400, 401, 422) and path.startswith("/token"):
            raise AccountAuthenticationFailed("Email or password was not recognized, or the email still needs confirmation.") from error
        if "already registered" in message.lower() or "already exists" in message.lower():
            raise AccountEmailTaken("An account already uses that email address. Sign in instead.") from error
        if path == "/signup" and error.code in (400, 422):
            raise AccountError("Supabase rejected account creation. Check the password and Supabase Auth settings.") from error
        raise AccountProviderUnavailable("Supabase could not complete the account request. Check the project URL and public key.") from error
    except (URLError, TimeoutError, json.JSONDecodeError) as error:
        raise AccountProviderUnavailable("WordPI could not reach Supabase. Check the project URL and try again.") from error


def _supabase_signup(email, password):
    result = _supabase_auth_request("/signup", {"email": email, "password": password})
    user = result.get("user") if isinstance(result, dict) and isinstance(result.get("user"), dict) else result
    if not isinstance(user, dict) or not user.get("id"):
        raise AccountProviderUnavailable("Supabase did not return an account ID. Check the Supabase Auth response.")
    identities = user.get("identities")
    if isinstance(identities, list) and not identities:
        raise AccountEmailTaken("An account already uses that email address. Sign in instead.")
    has_session = bool(
        isinstance(result, dict)
        and (result.get("session") or result.get("access_token"))
    )
    return {"supabase_user_id": str(user["id"]), "email": str(user.get("email") or email), "has_session": has_session}


def _supabase_signin(email, password):
    result = _supabase_auth_request(
        "/token?grant_type=password", {"email": email, "password": password}
    )
    user = result.get("user") if isinstance(result, dict) else None
    if not isinstance(user, dict) or not user.get("id"):
        raise AccountAuthenticationFailed("Email or password was not recognized, or the email still needs confirmation.")
    return {"supabase_user_id": str(user["id"]), "email": str(user.get("email") or email)}


def shared_freemodel_key():
    """Return the server-owned provider key used for wallet-metered calls."""
    return os.getenv("WORDPI_FREEMODEL_API_KEY", "").strip()


def supported_model():
    return os.getenv("WORDPI_BILLING_MODEL", SUPPORTED_MODEL_DEFAULT).strip()


def model_plan_token_rates(model):
    model = str(model or "").strip().lower()
    if "grok" in model:
        return None
    rates = MODEL_PLAN_TOKEN_RATES.get(model)
    if rates:
        return rates
    if model and model == supported_model().lower():
        return Decimal("8.4"), Decimal("42")
    return None


def model_supported(model):
    return model_plan_token_rates(model) is not None


def default_rewrite_model():
    preferred = "gpt-6-luna"
    return preferred if model_supported(preferred) else supported_model()


def rewrite_model_options():
    choices = (
        ("gpt-6-luna", "Low burn"),
        ("gemini-3.8-flash", "High burn"),
    )
    return [{"id": model, "label": label} for model, label in choices if model_supported(model)]


def public_status():
    is_enabled = enabled()
    return {
        "enabled": is_enabled,
        "accounts_enabled": supabase_configured(),
        "currency": "NGN",
        "minimum_topup_ngn": MIN_TOPUP_NGN,
        "ngn_per_pi": float(ngn_per_pi()),
        "database_shared": shared_database_configured(),
        "message": "Wallet and checkout are ready." if is_enabled else
            "Wallet top-ups are not available yet. Local rewrites still work.",
    }


def _connect():
    database_url = os.getenv("WORDPI_DATABASE_URL", "").strip()
    if database_url:
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as error:
            raise RuntimeError(
                "Shared WordPI storage needs psycopg. Install the project requirements before using WORDPI_DATABASE_URL."
            ) from error
        connection_uri, connection_options = _postgres_connection_options(database_url)
        connection = psycopg.connect(connection_uri, row_factory=dict_row, **connection_options)
        global _postgres_schema_ready
        try:
            with _postgres_schema_lock:
                if not _postgres_schema_ready:
                    for statement in POSTGRES_SCHEMA:
                        connection.execute(statement)
                    connection.execute("ALTER TABLE accounts ADD COLUMN IF NOT EXISTS supabase_user_id TEXT")
                    connection.execute(
                        "ALTER TABLE accounts ADD COLUMN IF NOT EXISTS email_confirmed INTEGER NOT NULL DEFAULT 1"
                    )
                    for statement in POSTGRES_INDEXES:
                        connection.execute(statement)
                    connection.commit()
                    _postgres_schema_ready = True
            return _PostgresConnection(connection)
        except Exception:
            connection.close()
            raise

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
        CREATE TABLE IF NOT EXISTS accounts (
            user_id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL UNIQUE,
            email TEXT NOT NULL COLLATE NOCASE UNIQUE,
            password_hash TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            supabase_user_id TEXT,
            email_confirmed INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS account_sessions (
            token_hash TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            created_at REAL NOT NULL,
            last_seen_at REAL NOT NULL,
            expires_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS account_sessions_user_time ON account_sessions(user_id, created_at);
        CREATE TABLE IF NOT EXISTS account_login_attempts (
            attempt_key TEXT PRIMARY KEY,
            failures INTEGER NOT NULL,
            window_started_at REAL NOT NULL,
            locked_until REAL NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS wallet_daily_allowances (
            user_id TEXT PRIMARY KEY,
            units INTEGER NOT NULL,
            interval_seconds INTEGER NOT NULL,
            next_refill_at REAL NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL
        );
    """)
    account_columns = {row["name"] for row in connection.execute("PRAGMA table_info(accounts)")}
    if "supabase_user_id" not in account_columns:
        connection.execute("ALTER TABLE accounts ADD COLUMN supabase_user_id TEXT")
    if "email_confirmed" not in account_columns:
        connection.execute("ALTER TABLE accounts ADD COLUMN email_confirmed INTEGER NOT NULL DEFAULT 0")
    connection.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS accounts_supabase_user_id ON accounts(supabase_user_id)"
    )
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


def _account_token_hash(token):
    return hashlib.sha256(str(token or "").encode("utf8")).hexdigest()


def normalize_account_email(email):
    value = str(email or "").strip().lower()
    if len(value) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
        raise AccountAuthenticationFailed("Enter a valid email address and password.")
    return value


def _validate_account_password(password):
    password = str(password or "")
    if len(password) < ACCOUNT_PASSWORD_MIN_LENGTH:
        raise AccountError(f"Use a password with at least {ACCOUNT_PASSWORD_MIN_LENGTH} characters.")
    if len(password) > 1024:
        raise AccountError("That password is too long.")
    return password


def _new_account_id():
    return "WP-" + secrets.token_hex(8).upper()


def _new_account_session(connection, user_id):
    token = secrets.token_urlsafe(32)
    now = time.time()
    connection.execute("DELETE FROM account_sessions WHERE expires_at<=?", (now,))
    connection.execute(
        "INSERT INTO account_sessions(token_hash, user_id, created_at, last_seen_at, expires_at) VALUES (?, ?, ?, ?, ?)",
        (_account_token_hash(token), user_id, now, now, now + ACCOUNT_SESSION_TTL_SECONDS),
    )
    return token


def _public_account_row(row, *, authenticated=False):
    return {
        "linked": bool(row),
        "authenticated": bool(row and authenticated),
        "pending_confirmation": bool(row and not row["email_confirmed"]),
        "email": row["email"] if row else None,
        "account_id": row["account_id"] if row else None,
    }


def account_for_user(user_id, *, authenticated=False):
    if not user_id:
        return _public_account_row(None)
    with _connect() as connection:
        row = connection.execute(
            "SELECT email, account_id, email_confirmed FROM accounts WHERE user_id=?", (user_id,)
        ).fetchone()
    return _public_account_row(row, authenticated=authenticated)


def _account_session_user(token):
    if not token or len(token) > 128:
        return None
    now = time.time()
    with _connect() as connection:
        row = connection.execute(
            "SELECT user_id FROM account_sessions WHERE token_hash=? AND expires_at>?",
            (_account_token_hash(token), now),
        ).fetchone()
        if not row:
            return None
        user_id = row["user_id"]
        connection.execute(
            "UPDATE account_sessions SET last_seen_at=? WHERE token_hash=?",
            (now, _account_token_hash(token)),
        )
    return user_id


def account_session_user(request):
    return _account_session_user(request.cookies.get(ACCOUNT_SESSION_COOKIE, ""))


def _wallet_cookie_user(request):
    user_id = _unsign(request.cookies.get("wordpi_wallet_session", ""))
    if not user_id:
        return None
    with _connect() as connection:
        exists = connection.execute("SELECT 1 FROM wallets WHERE user_id=?", (user_id,)).fetchone()
    return user_id if exists else None


def anonymous_wallet_user(request):
    """Return the current signed browser wallet, without creating one."""
    return _wallet_cookie_user(request)


def _wallet_has_pending_value(user_id, connection=None):
    owns_connection = connection is None
    connection = connection or _connect()
    try:
        row = connection.execute(
            _for_update("SELECT balance_units FROM wallets WHERE user_id=?"), (user_id,)
        ).fetchone()
        if row and int(row["balance_units"]) > 0:
            return True
        pending_payment = connection.execute(
            "SELECT 1 FROM payments WHERE user_id=? AND status IN ('initializing', 'pending') LIMIT 1",
            (user_id,),
        ).fetchone()
        pending_reservation = connection.execute(
            "SELECT 1 FROM reservations WHERE user_id=? AND settled_units IS NULL LIMIT 1",
            (user_id,),
        ).fetchone()
    finally:
        if owns_connection:
            connection.close()
    return bool(pending_payment or pending_reservation)


def _login_attempt_key(email, remote_key):
    value = (str(remote_key or "")[:160] + "\0" + str(email or "")[:254]).encode("utf8")
    return hmac.new(_secret(), b"wordpi-account-login\0" + value, hashlib.sha256).hexdigest()


def _record_login_failure(connection, attempt_key, now):
    row = connection.execute(
        "SELECT failures, window_started_at FROM account_login_attempts WHERE attempt_key=?",
        (attempt_key,),
    ).fetchone()
    if not row or now - float(row["window_started_at"]) > 900:
        failures = 1
        window_started_at = now
    else:
        failures = int(row["failures"]) + 1
        window_started_at = float(row["window_started_at"])
    locked_until = now + 900 if failures >= 5 else 0
    connection.execute(
        "INSERT INTO account_login_attempts(attempt_key, failures, window_started_at, locked_until) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(attempt_key) DO UPDATE SET failures=excluded.failures, window_started_at=excluded.window_started_at, locked_until=excluded.locked_until",
        (attempt_key, failures, window_started_at, locked_until),
    )


def register_account(user_id, email, password):
    email = normalize_account_email(email)
    password = _validate_account_password(password)
    if not supabase_configured():
        raise AccountProviderUnavailable(
            "Supabase account sign-in is not configured. Add the Supabase project URL and public anon or publishable key to .env, then restart WordPI."
        )
    with _connect() as connection:
        wallet_exists = connection.execute("SELECT 1 FROM wallets WHERE user_id=?", (user_id,)).fetchone()
        if not wallet_exists:
            raise AccountError("The current wallet could not be found. Refresh the page and try again.")
        wallet_account = connection.execute(
            "SELECT supabase_user_id FROM accounts WHERE user_id=?", (user_id,)
        ).fetchone()
        if wallet_account and wallet_account["supabase_user_id"]:
            raise AccountAlreadyExists("This wallet already has a WordPI account. Sign in instead.")
        email_account = connection.execute(
            "SELECT user_id FROM accounts WHERE lower(email)=?", (email,)
        ).fetchone()
        if email_account and email_account["user_id"] != user_id:
            raise AccountEmailTaken("An account already uses that email address. Sign in instead.")
    identity = _supabase_signup(email, password)
    now = time.time()
    with _connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT * FROM accounts WHERE user_id=?", (user_id,)).fetchone()
        remote_row = connection.execute(
            "SELECT user_id FROM accounts WHERE supabase_user_id=?", (identity["supabase_user_id"],)
        ).fetchone()
        email_row = connection.execute(
            "SELECT user_id FROM accounts WHERE lower(email)=?", (email,)
        ).fetchone()
        if remote_row and remote_row["user_id"] != user_id:
            connection.rollback()
            raise AccountEmailTaken("That Supabase account is already linked to a WordPI wallet. Sign in instead.")
        if email_row and email_row["user_id"] != user_id:
            connection.rollback()
            raise AccountEmailTaken("An account already uses that email address. Sign in instead.")
        if row and row["supabase_user_id"] and row["supabase_user_id"] != identity["supabase_user_id"]:
            connection.rollback()
            raise AccountAlreadyExists("This wallet already has a WordPI account. Sign in instead.")
        account_id = row["account_id"] if row else _new_account_id()
        if row:
            connection.execute(
                "UPDATE accounts SET account_id=?, email=?, password_hash='', supabase_user_id=?, email_confirmed=? WHERE user_id=?",
                (account_id, email, identity["supabase_user_id"], int(identity["has_session"]), user_id),
            )
        else:
            connection.execute(
                "INSERT INTO accounts(user_id, account_id, email, password_hash, created_at, supabase_user_id, email_confirmed) "
                "VALUES (?, ?, ?, '', ?, ?, ?)",
                (user_id, account_id, email, now, identity["supabase_user_id"], int(identity["has_session"])),
            )
        token = _new_account_session(connection, user_id) if identity["has_session"] else None
        connection.commit()
    account = {
        "linked": True,
        "authenticated": bool(token),
        "pending_confirmation": not bool(token),
        "email": email,
        "account_id": account_id,
    }
    return {"token": token, "account": account}


def login_account(email, password, *, remote_key="", current_wallet_id=None):
    try:
        email = normalize_account_email(email)
    except AccountAuthenticationFailed:
        email = str(email or "").strip().lower()[:254]
    password = str(password or "")
    if len(password) > 1024:
        raise AccountAuthenticationFailed("Email or password was not recognized, or the email still needs confirmation.")
    if not supabase_configured():
        raise AccountProviderUnavailable(
            "Supabase account sign-in is not configured. Add the Supabase project URL and public anon or publishable key to .env, then restart WordPI."
        )
    attempt_key = _login_attempt_key(email, remote_key)
    now = time.time()
    with _connect() as connection:
        attempt = connection.execute(
            "SELECT locked_until FROM account_login_attempts WHERE attempt_key=?", (attempt_key,)
        ).fetchone()
        if attempt and float(attempt["locked_until"]) > now:
            raise AccountRateLimited("Too many sign-in attempts. Wait 15 minutes, then try again.")
    try:
        identity = _supabase_signin(email, password)
    except AccountAuthenticationFailed:
        with _connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            _record_login_failure(connection, attempt_key, now)
        raise
    with _connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT user_id, account_id, email, supabase_user_id FROM accounts WHERE supabase_user_id=?",
            (identity["supabase_user_id"],),
        ).fetchone()
        email_row = connection.execute(
            "SELECT user_id, account_id, email, supabase_user_id FROM accounts WHERE lower(email)=?",
            (email,),
        ).fetchone()
        if row:
            target_user_id = row["user_id"]
        elif email_row and not email_row["supabase_user_id"]:
            target_user_id = email_row["user_id"]
            row = email_row
        elif email_row:
            connection.rollback()
            raise AccountAuthenticationFailed("Email or password was not recognized.")
        elif current_wallet_id:
            wallet_account = connection.execute(
                "SELECT user_id, account_id, email, supabase_user_id FROM accounts WHERE user_id=?",
                (current_wallet_id,),
            ).fetchone()
            if wallet_account and wallet_account["supabase_user_id"] != identity["supabase_user_id"]:
                connection.rollback()
                raise AccountWalletConflict(
                    "This browser wallet is already linked to a different WordPI account. No balance was moved."
                )
            target_user_id = current_wallet_id
            row = wallet_account
        else:
            target_user_id = secrets.token_hex(24)
            connection.execute(
                "INSERT INTO wallets(user_id, balance_units, created_at) VALUES (?, 0, ?)",
                (target_user_id, now),
            )
        if current_wallet_id and current_wallet_id != target_user_id and _wallet_has_pending_value(current_wallet_id, connection):
            connection.rollback()
            raise AccountWalletConflict(
                "This browser has a separate wallet with PI or a payment in progress. Sign in from a clean browser session, or finish that payment first. No balance was moved."
            )
        if row:
            account_id = row["account_id"]
            connection.execute(
                "UPDATE accounts SET email=?, password_hash='', supabase_user_id=?, email_confirmed=1 WHERE user_id=?",
                (email, identity["supabase_user_id"], target_user_id),
            )
        else:
            account_id = _new_account_id()
            try:
                connection.execute(
                    "INSERT INTO accounts(user_id, account_id, email, password_hash, created_at, supabase_user_id, email_confirmed) "
                    "VALUES (?, ?, ?, '', ?, ?, 1)",
                    (target_user_id, account_id, email, now, identity["supabase_user_id"]),
                )
            except Exception as error:
                if not isinstance(error, sqlite3.IntegrityError) and getattr(error, "sqlstate", None) != "23505":
                    raise
                connection.rollback()
                raise AccountEmailTaken("That email is already linked to another WordPI wallet.") from error
        connection.execute("DELETE FROM account_login_attempts WHERE attempt_key=?", (attempt_key,))
        token = _new_account_session(connection, target_user_id)
        connection.commit()
    return {"token": token, "account": {
        "linked": True,
        "authenticated": True,
        "pending_confirmation": False,
        "email": email,
        "account_id": account_id,
    }}


def revoke_account_session(token):
    if token:
        with _connect() as connection:
            connection.execute("DELETE FROM account_sessions WHERE token_hash=?", (_account_token_hash(token),))


def session_user(request, *, create=False):
    account_user_id = _account_session_user(request.cookies.get(ACCOUNT_SESSION_COOKIE, ""))
    if account_user_id:
        return account_user_id, False
    user_id = _wallet_cookie_user(request)
    if user_id:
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


def set_account_session_cookie(response, token, request):
    response.set_cookie(
        ACCOUNT_SESSION_COOKIE, token, max_age=ACCOUNT_SESSION_TTL_SECONDS,
        httponly=True, secure=request.url.scheme == "https", samesite="lax", path="/",
    )


def clear_session_cookies(response, request):
    secure = request.url.scheme == "https"
    for name in (ACCOUNT_SESSION_COOKIE, "wordpi_wallet_session"):
        response.set_cookie(name, "", max_age=0, expires=0, httponly=True, secure=secure, samesite="lax", path="/")


def wallet(user_id):
    _release_stale_reservations(user_id)
    _apply_due_daily_refill(user_id)
    with _connect() as connection:
        row = connection.execute("SELECT balance_units FROM wallets WHERE user_id=?", (user_id,)).fetchone()
        reserved_row = connection.execute(
            "SELECT COALESCE(SUM(reserved_units), 0) AS units FROM reservations "
            "WHERE user_id=? AND settled_units IS NULL", (user_id,)
        ).fetchone()
    units = int(row["balance_units"]) if row else 0
    reserved_units = int(reserved_row["units"] or 0) if reserved_row else 0
    return {
        "balance_units": units,
        "reserved_units": reserved_units,
        "total_units": units + reserved_units,
        "balance_pi": float(pi_for_plan_units(units)),
        "balance_ngn": float(Decimal(units) * price_per_plan_unit()),
    }


def configure_daily_refill(user_id, units, *, interval_seconds=86_400, starts_at=None):
    units = int(units)
    interval_seconds = int(interval_seconds)
    if units <= 0 or interval_seconds <= 0:
        raise ValueError("Daily wallet allowance and interval must be positive.")
    now = time.time()
    next_refill_at = float(starts_at) if starts_at is not None else now + interval_seconds
    with _connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        if not connection.execute("SELECT 1 FROM wallets WHERE user_id=?", (user_id,)).fetchone():
            connection.rollback()
            raise ValueError("The wallet for this daily allowance could not be found.")
        connection.execute(
            "INSERT INTO wallet_daily_allowances(user_id, units, interval_seconds, next_refill_at, active, created_at) "
            "VALUES (?, ?, ?, ?, 1, ?) ON CONFLICT(user_id) DO UPDATE SET units=excluded.units, "
            "interval_seconds=excluded.interval_seconds, next_refill_at=excluded.next_refill_at, active=1",
            (user_id, units, interval_seconds, next_refill_at, now),
        )
        connection.commit()


def daily_refill_status(user_id):
    with _connect() as connection:
        row = connection.execute(
            "SELECT units, interval_seconds, next_refill_at FROM wallet_daily_allowances WHERE user_id=? AND active=1",
            (user_id,),
        ).fetchone()
    if not row:
        return {"enabled": False}
    return {
        "enabled": True,
        "units": int(row["units"]),
        "tokens": int(row["units"]),
        "amount_ngn": float(Decimal(int(row["units"])) * price_per_plan_unit()),
        "interval_seconds": int(row["interval_seconds"]),
        "next_refill_at": float(row["next_refill_at"]),
    }


def _test_refill_target(user_id):
    enabled_flag = os.getenv("WORDPI_TEST_REFILL_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")
    target_email = os.getenv("WORDPI_TEST_REFILL_EMAIL", "").strip().lower()
    try:
        target_ngn = Decimal(os.getenv("WORDPI_TEST_REFILL_NGN", "10000"))
        target_units = units_for_ngn(target_ngn)
    except (TypeError, ValueError):
        return None
    if not enabled_flag or not target_email or target_ngn <= 0 or target_units <= 0:
        return None
    with _connect() as connection:
        row = connection.execute(
            "SELECT email FROM accounts WHERE user_id=?", (user_id,)
        ).fetchone()
    allowance = daily_refill_status(user_id)
    if (row and row["email"].strip().lower() == target_email
            and allowance.get("enabled") and allowance.get("units") == target_units):
        return target_units
    return None


def test_refill_enabled(user_id):
    return _test_refill_target(user_id) is not None


def test_refill_amount_ngn(user_id):
    if _test_refill_target(user_id) is None:
        return None
    return float(Decimal(os.getenv("WORDPI_TEST_REFILL_NGN", "10000")))


def refill_test_wallet(user_id):
    """Top this explicitly configured local test account up to its daily allowance."""
    target_units = _test_refill_target(user_id)
    if target_units is None:
        raise AccountError("On-demand test refill is not enabled for this account.")
    target_ngn = test_refill_amount_ngn(user_id)
    now = time.time()
    with _connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        pending = connection.execute(
            "SELECT 1 FROM reservations WHERE user_id=? AND settled_units IS NULL LIMIT 1", (user_id,)
        ).fetchone()
        if pending:
            connection.rollback()
            raise AccountError("Wait for the current rewrite to finish before refilling the test balance.")
        row = connection.execute(
            _for_update("SELECT balance_units FROM wallets WHERE user_id=?"), (user_id,)
        ).fetchone()
        if not row:
            connection.rollback()
            raise AccountError("The wallet for this test account could not be found.")
        delta_units = max(0, target_units - int(row["balance_units"]))
        if delta_units:
            connection.execute(
                "UPDATE wallets SET balance_units=balance_units+? WHERE user_id=?", (delta_units, user_id)
            )
            connection.execute(
                "INSERT INTO wallet_ledger(id, user_id, kind, delta_units, reference, created_at) "
                "VALUES (?, ?, 'test_refill', ?, ?, ?)",
                (uuid.uuid4().hex, user_id, delta_units, "test-refill:" + uuid.uuid4().hex, now),
            )
        connection.commit()
    return {
        "added_units": delta_units,
        "target_units": target_units,
        "target_ngn": target_ngn,
        "wallet": wallet(user_id),
    }


def apply_due_daily_refills():
    now = time.time()
    with _connect() as connection:
        rows = connection.execute(
            "SELECT user_id FROM wallet_daily_allowances WHERE active=1 AND next_refill_at<=?",
            (now,),
        ).fetchall()
    applied = 0
    for row in rows:
        _apply_due_daily_refill(row["user_id"])
        applied += 1
    return applied


def _apply_due_daily_refill(user_id):
    now = time.time()
    with _connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        allowance = connection.execute(
            _for_update("SELECT units, interval_seconds, next_refill_at FROM wallet_daily_allowances WHERE user_id=? AND active=1"),
            (user_id,),
        ).fetchone()
        if not allowance or float(allowance["next_refill_at"]) > now:
            connection.commit()
            return 0
        pending = connection.execute(
            "SELECT 1 FROM reservations WHERE user_id=? AND settled_units IS NULL LIMIT 1",
            (user_id,),
        ).fetchone()
        if pending:
            connection.commit()
            return 0
        wallet_row = connection.execute(
            _for_update("SELECT balance_units FROM wallets WHERE user_id=?"), (user_id,)
        ).fetchone()
        if not wallet_row:
            connection.rollback()
            return 0
        allowance_units = int(allowance["units"])
        delta_units = max(0, allowance_units - int(wallet_row["balance_units"]))
        if delta_units:
            connection.execute(
                "UPDATE wallets SET balance_units=balance_units+? WHERE user_id=?",
                (delta_units, user_id),
            )
            connection.execute(
                "INSERT INTO wallet_ledger(id, user_id, kind, delta_units, reference, created_at) "
                "VALUES (?, ?, 'refill', ?, ?, ?)",
                (uuid.uuid4().hex, user_id, delta_units,
                 f"daily-refill:{user_id}:{float(allowance['next_refill_at']):.9f}", now),
            )
        connection.execute(
            "UPDATE wallet_daily_allowances SET next_refill_at=? WHERE user_id=?",
            (now + int(allowance["interval_seconds"]), user_id),
        )
        connection.commit()
    return delta_units


def _release_stale_reservations(user_id, *, age_seconds=600):
    cutoff = time.time() - age_seconds
    with _connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        rows = connection.execute(
            _for_update("SELECT id, job_id, model, reserved_units FROM reservations WHERE user_id=? AND settled_units IS NULL AND created_at<?"),
            (user_id, cutoff),
        ).fetchall()
        for row in rows:
            connection.execute(
                "UPDATE wallets SET balance_units=balance_units+? WHERE user_id=?",
                (row["reserved_units"], user_id),
            )
            connection.execute("UPDATE reservations SET settled_units=0 WHERE id=?", (row["id"],))
            connection.execute(
                "INSERT INTO wallet_ledger(id, user_id, job_id, kind, delta_units, reference, model, created_at) VALUES (?, ?, ?, 'release', ?, ?, ?, ?) ON CONFLICT DO NOTHING",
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
        current = connection.execute(
            _for_update("SELECT status FROM payments WHERE reference=?"), (reference,)
        ).fetchone()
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
    """Translate provider usage into WordPI weighted PI-token units for the chosen model."""
    rates = model_plan_token_rates(model)
    if rates is None or not isinstance(provider_usage, dict):
        return None
    def count(value):
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0
    input_tokens = count(provider_usage.get("prompt_tokens", provider_usage.get("input_tokens")))
    output_tokens = count(provider_usage.get("completion_tokens", provider_usage.get("output_tokens")))
    details = provider_usage.get("completion_tokens_details") or provider_usage.get("output_tokens_details") or {}
    reasoning_tokens = count(details.get("reasoning_tokens")) if isinstance(details, dict) else 0
    input_rate, output_rate = rates
    reasoning_rate = input_rate if input_rate == output_rate else output_rate / Decimal("2")
    units = (
        Decimal(input_tokens) * input_rate
        + Decimal(output_tokens) * output_rate
        + Decimal(reasoning_tokens) * reasoning_rate
    )
    return int(units.to_integral_value(rounding=ROUND_CEILING))


def estimate_plan_units(model, input_chars, output_chars):
    rates = model_plan_token_rates(model)
    if rates is None:
        return None
    input_tokens = (Decimal(max(0, int(input_chars))) / Decimal("3.5")).to_integral_value(rounding=ROUND_CEILING)
    output_tokens = (Decimal(max(0, int(output_chars))) / Decimal("3.5")).to_integral_value(rounding=ROUND_CEILING)
    input_rate, output_rate = rates
    units = input_tokens * input_rate + output_tokens * output_rate
    return int(units.to_integral_value(rounding=ROUND_CEILING))


def request_context():
    return _session_user.get(), _session_job.get()


def request_model(default_model=None):
    return _session_model.get() or default_model or supported_model()


def reserved_units_for_job(job_id):
    if not job_id:
        return 0
    with _connect() as connection:
        row = connection.execute(
            "SELECT COALESCE(SUM(reserved_units), 0) AS units FROM reservations "
            "WHERE job_id=? AND settled_units IS NULL", (job_id,)
        ).fetchone()
    return int(row["units"] or 0) if row else 0


def job_owner(job_id):
    with _connect() as connection:
        row = connection.execute("SELECT user_id FROM job_owners WHERE job_id=?", (job_id,)).fetchone()
    return row["user_id"] if row else None


@contextmanager
def job_context(user_id, job_id, model=None):
    user_token = _session_user.set(user_id)
    job_token = _session_job.set(job_id)
    model_token = _session_model.set(model)
    if user_id:
        with _connect() as connection:
            connection.execute(
                "INSERT INTO job_owners(job_id, user_id, created_at) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                (job_id, user_id, time.time()),
            )
    try:
        yield
    finally:
        _session_model.reset(model_token)
        _session_job.reset(job_token)
        _session_user.reset(user_token)


def reserve_request(user_id, job_id, model, input_chars, max_output_tokens):
    if not user_id:
        return None
    if not enabled() or not model_supported(model):
        raise RuntimeError("Prepaid wallet generation is available only with a supported FreeModel model.")
    _release_stale_reservations(user_id)
    _apply_due_daily_refill(user_id)
    input_rate, output_rate = model_plan_token_rates(model)
    chars_per_token = Decimal("3.0") if model == "gpt-6-luna" else Decimal("2.5")
    output_safety_factor = Decimal("1.1") if model == "gpt-6-luna" else Decimal("1.5")
    input_bound = (Decimal(max(0, int(input_chars))) / chars_per_token).to_integral_value(rounding=ROUND_CEILING)
    output_bound = Decimal(max(0, int(max_output_tokens)))
    reserve_estimate = input_bound * input_rate + output_bound * output_rate * output_safety_factor
    reserve_units = int(reserve_estimate.to_integral_value(rounding=ROUND_CEILING))
    reserve_units = max(1, reserve_units)
    reservation_id = uuid.uuid4().hex
    with _connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            _for_update("SELECT balance_units FROM wallets WHERE user_id=?"), (user_id,)
        ).fetchone()
        balance = int(row["balance_units"]) if row else 0
        if balance < reserve_units:
            connection.rollback()
            raise WalletInsufficientBalanceError(
                f"This request needs a safety reserve of {reserve_units:,} PI tokens, but your balance is "
                f"{balance:,} PI tokens. The request was not sent and no PI tokens were deducted. "
                "Choose a lower-cost model or shorten this section."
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
        current = connection.execute(
            _for_update("SELECT settled_units FROM reservations WHERE id=?"), (reservation_id,)
        ).fetchone()
        if not current or current["settled_units"] is not None:
            connection.commit()
            return int(current["settled_units"]) if current and current["settled_units"] is not None else None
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
    _apply_due_daily_refill(reservation["user_id"])
    return actual


def recent_ledger(user_id, limit=30):
    with _connect() as connection:
        rows = connection.execute(
            "SELECT kind, delta_units, created_at, job_id FROM wallet_ledger WHERE user_id=? AND kind IN ('topup', 'usage', 'grant', 'refill', 'test_refill') ORDER BY created_at DESC LIMIT ?",
            (user_id, limit),
        ).fetchall()
    return [dict(row) for row in rows]
