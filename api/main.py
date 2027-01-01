import asyncio
from hashlib import sha256
import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request as URLRequest, urlopen

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

import ghostwriter
from ghostwriter import billing, config, document_export, document_jobs, local_settings, review_memory, usage
from .review import router as review_router

_logger = logging.getLogger(__name__)
_daily_refill_task = None

app = FastAPI(
    title="WordPI API",
    version="1.1.0",
    openapi_tags=[
        {
            "name": "rewrite",
            "description": "Rewrite documents in the author's voice.",
        },
    ],
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(review_router)


class LocalSettingsInput(BaseModel):
    provider: Literal["gemini", "freemodel", "groq"]
    gemini_api_key: str | None = Field(default=None, max_length=4096)
    freemodel_api_key: str | None = Field(default=None, max_length=4096)
    groq_api_key: str | None = Field(default=None, max_length=4096)
    clear_gemini: bool = False
    clear_freemodel: bool = False
    clear_groq: bool = False
    gemini_model: str = Field(min_length=1, max_length=160)
    freemodel_model: str = Field(min_length=1, max_length=160)
    groq_model: str = Field(default=config.GROQ_MODEL, min_length=1, max_length=160)
    freemodel_reasoning_effort: Literal["minimal", "low", "medium", "high"] = "minimal"
    groq_reasoning_effort: Literal["low", "medium", "high"] = "medium"

    @field_validator("gemini_api_key", "freemodel_api_key", "groq_api_key")
    @classmethod
    def validate_api_key(cls, value):
        if value is not None and any(ord(character) < 33 or ord(character) > 126 for character in value.strip()):
            raise ValueError("API keys must be printable characters without spaces or line breaks.")
        return value.strip() if value is not None else None

    @field_validator("gemini_model", "freemodel_model", "groq_model")
    @classmethod
    def validate_model_name(cls, value):
        value = value.strip()
        if not re.fullmatch(r"[A-Za-z0-9_./-]+", value):
            raise ValueError("Model names may contain letters, numbers, dots, underscores, slashes, and hyphens.")
        return value


class ModelCatalogInput(BaseModel):
    provider: Literal["gemini", "freemodel", "groq"]
    api_key: str | None = Field(default=None, max_length=4096)

    @field_validator("api_key")
    @classmethod
    def validate_api_key(cls, value):
        if value is not None and any(ord(character) < 33 or ord(character) > 126 for character in value.strip()):
            raise ValueError("API keys must be printable characters without spaces or line breaks.")
        return value.strip() if value is not None else None


class ProviderTestInput(BaseModel):
    provider: Literal["gemini", "freemodel", "groq"]
    api_key: str | None = Field(default=None, max_length=4096)
    model: str = Field(min_length=1, max_length=160)
    reasoning_effort: Literal["minimal", "low", "medium", "high"] = "minimal"

    @field_validator("api_key")
    @classmethod
    def validate_api_key(cls, value):
        if value is not None and any(ord(character) < 33 or ord(character) > 126 for character in value.strip()):
            raise ValueError("API keys must be printable characters without spaces or line breaks.")
        return value.strip() if value is not None else None

    @field_validator("model")
    @classmethod
    def validate_model_name(cls, value):
        value = value.strip()
        if not re.fullmatch(r"[A-Za-z0-9_./-]+", value):
            raise ValueError("Model names may contain letters, numbers, dots, underscores, slashes, and hyphens.")
        return value


class WalletTopupInput(BaseModel):
    amount_ngn: int = Field(ge=1000, le=2_000_000)
    email: str = Field(min_length=3, max_length=254)

    @field_validator("email")
    @classmethod
    def validate_email(cls, value):
        value = value.strip()
        if "@" not in value or value.startswith("@") or value.endswith("@"):
            raise ValueError("Enter a valid email address for the payment receipt.")
        return value


class AccountCredentialsInput(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=1024)

    @field_validator("email")
    @classmethod
    def validate_account_email(cls, value):
        return value.strip()


class AuthorDocumentInput(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    topic: str = Field(min_length=4, max_length=6000)
    audience: str = Field(default="", max_length=1200)
    instructions: str = Field(default="", max_length=4000)
    target_words: int = Field(default=600, ge=150, le=1000)

    @field_validator("title", "topic", "audience", "instructions")
    @classmethod
    def trim_author_document_fields(cls, value):
        return value.strip()


class AuthorChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=8000)

    @field_validator("content")
    @classmethod
    def trim_author_chat_message(cls, value):
        return value.strip()


class AuthorChatInput(BaseModel):
    messages: list[AuthorChatMessage] = Field(min_length=1, max_length=16)
    compare_document_rewrite: bool = False

    @field_validator("messages")
    @classmethod
    def validate_author_chat_history(cls, messages):
        if messages[-1].role != "user":
            raise ValueError("The latest chat message must be from the user.")
        if sum(len(message.content) for message in messages) > 24000:
            raise ValueError("The recent conversation is too long. Start a new chat or shorten your message.")
        return messages


def _require_local_origin(request: Request):
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.url.netloc:
        raise HTTPException(status_code=403, detail="Local settings are available only to this workspace.")


def _require_same_origin(request: Request):
    origin = request.headers.get("origin")
    if not origin:
        referer = request.headers.get("referer")
        origin = f"{urlsplit(referer).scheme}://{urlsplit(referer).netloc}" if referer else ""
    if not origin or urlsplit(origin).netloc != request.url.netloc:
        raise HTTPException(status_code=403, detail="This request must come from the WordPI workspace.")


@app.get("/billing/status")
def billing_status(request: Request, response: Response):
    info = billing.public_status()
    if info["enabled"]:
        user_id, created = billing.session_user(request, create=True)
        if created:
            billing.set_session_cookie(response, user_id, request)
        wallet_state = billing.wallet(user_id)
        account_session_user = billing.account_session_user(request)
        info["account"] = billing.account_for_user(
            user_id, authenticated=account_session_user == user_id,
        )
        info["account"]["daily_refill"] = billing.daily_refill_status(user_id)
        info["test_refill_enabled"] = (
            account_session_user == user_id and billing.test_refill_enabled(user_id)
        )
        info["test_refill_ngn"] = (
            billing.test_refill_amount_ngn(user_id) if info["test_refill_enabled"] else None
        )
        info["rewrite_models"] = billing.rewrite_model_options()
        info["default_rewrite_model"] = billing.default_rewrite_model()
        info["wallet"] = {
            "balance_pi": wallet_state["balance_pi"],
            "balance_units": wallet_state["balance_units"],
            "reserved_units": wallet_state["reserved_units"],
            "total_units": wallet_state["total_units"],
            "balance_ngn": wallet_state["balance_ngn"],
        }
        info["recent"] = [
            {
                "kind": item["kind"],
                "delta_units": item["delta_units"],
                "delta_pi": (1 if item["delta_units"] >= 0 else -1) * float(
                    billing.pi_for_plan_units(abs(item["delta_units"]))
                ),
                "delta_ngn": (1 if item["delta_units"] >= 0 else -1) * float(
                    billing.price_per_plan_unit() * abs(item["delta_units"])
                ),
                "created_at": item["created_at"],
            }
            for item in billing.recent_ledger(user_id, 12)
        ]
    else:
        info["account"] = {"authenticated": False, "email": None, "account_id": None}
        info["wallet"] = {"balance_pi": 0, "balance_ngn": 0}
        info["recent"] = []
    info["author_voice_generation"] = _author_voice_generation_status()
    return info


@app.post("/account/register")
def account_register(data: AccountCredentialsInput, request: Request, response: Response):
    _require_same_origin(request)
    if not billing.enabled():
        raise HTTPException(status_code=503, detail=billing.public_status()["message"])
    user_id, created = billing.session_user(request, create=True)
    try:
        result = billing.register_account(user_id, data.email, data.password)
    except billing.AccountEmailTaken as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except billing.AccountAlreadyExists as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except billing.AccountProviderUnavailable as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    except billing.AccountError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    if result["token"]:
        billing.set_account_session_cookie(response, result["token"], request)
        response.delete_cookie("wordpi_wallet_session", path="/", secure=request.url.scheme == "https", httponly=True, samesite="lax")
    elif created:
        billing.set_session_cookie(response, user_id, request)
    message = (
        "Your current wallet is linked. Check your email for the Supabase confirmation, then sign in."
        if result["account"]["pending_confirmation"]
        else "Your current WordPI wallet is now linked to this account."
    )
    return {"account": result["account"], "message": message}


@app.post("/account/login")
def account_login(data: AccountCredentialsInput, request: Request, response: Response):
    _require_same_origin(request)
    if not billing.enabled():
        raise HTTPException(status_code=503, detail=billing.public_status()["message"])
    remote_key = request.client.host if request.client else "unknown"
    try:
        result = billing.login_account(
            data.email, data.password, remote_key=remote_key,
            current_wallet_id=billing.anonymous_wallet_user(request),
        )
    except billing.AccountRateLimited as error:
        raise HTTPException(status_code=429, detail=str(error)) from error
    except billing.AccountWalletConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except billing.AccountAuthenticationFailed as error:
        raise HTTPException(status_code=401, detail=str(error)) from error
    except billing.AccountProviderUnavailable as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    except billing.AccountError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    billing.set_account_session_cookie(response, result["token"], request)
    response.delete_cookie("wordpi_wallet_session", path="/", secure=request.url.scheme == "https", httponly=True, samesite="lax")
    return {"account": result["account"], "message": "Signed in to your WordPI account."}


@app.post("/account/logout")
def account_logout(request: Request, response: Response):
    _require_same_origin(request)
    billing.revoke_account_session(request.cookies.get(billing.ACCOUNT_SESSION_COOKIE, ""))
    billing.clear_session_cookies(response, request)
    return {"signed_out": True}


@app.post("/privacy/clear-browser-data", tags=["settings"], summary="Clear WordPI browser data")
def clear_browser_data(request: Request, response: Response):
    _require_same_origin(request)

    wallet_cookie = request.cookies.get("wordpi_wallet_session", "")
    account_token = request.cookies.get(billing.ACCOUNT_SESSION_COOKIE, "")
    if wallet_cookie:
        try:
            wallet_user = billing.anonymous_wallet_user(request)
            account_user = billing.account_session_user(request) if account_token else None
            if wallet_user and account_user != wallet_user and billing._wallet_has_pending_value(wallet_user):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "This browser has an anonymous wallet with a balance or pending payment. "
                        "Create an account or sign in before clearing its cookie so you can keep access."
                    ),
                )
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(
                status_code=503,
                detail="WordPI could not verify this browser's wallet. Its cookies were kept to protect your balance.",
            ) from None

    local_keys_cleared = False
    key_warning = ""
    if not billing.enabled():
        try:
            local_settings.save({
                "gemini_api_key": "",
                "freemodel_api_key": "",
                "groq_api_key": "",
            })
            local_keys_cleared = True
        except Exception:
            _logger.exception("Could not clear locally saved provider keys")
            key_warning = "Saved provider keys could not be cleared. Try again from Settings."

    session_revoked = True
    if account_token:
        try:
            billing.revoke_account_session(account_token)
        except Exception:
            _logger.warning("Could not revoke a WordPI browser session during local data clearing")
            session_revoked = False
    billing.clear_session_cookies(response, request)
    return {
        "signed_out": True,
        "session_revoked": session_revoked,
        "local_keys_cleared": local_keys_cleared,
        "warning": key_warning,
    }


@app.post("/billing/topup")
def billing_topup(data: WalletTopupInput, request: Request, response: Response):
    _require_same_origin(request)
    if not billing.enabled():
        raise HTTPException(status_code=503, detail=billing.public_status()["message"])
    user_id, _created = billing.session_user(request, create=False)
    if not user_id:
        raise HTTPException(
            status_code=401,
            detail="Create a WordPI account or sign in before adding PI. Your current browser wallet will be linked when you create an account.",
        )
    if billing.account_session_user(request) != user_id:
        raise HTTPException(
            status_code=401,
            detail="Create a WordPI account or sign in before adding PI. Your current browser wallet will be linked when you create an account.",
        )
    public_url = os.getenv("WORDPI_PUBLIC_URL", "").strip().rstrip("/") or str(request.base_url).rstrip("/")
    try:
        result = billing.initialize_payment(
            user_id, data.amount_ngn, data.email,
            public_url + "/billing/callback",
            public_url + "/billing/korapay/webhook",
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except RuntimeError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    result["credits_pi"] = float(billing.pi_for_plan_units(billing.units_for_ngn(data.amount_ngn)))
    return result


@app.post("/billing/test-refill")
def billing_test_refill(request: Request):
    _require_same_origin(request)
    if not billing.enabled():
        raise HTTPException(status_code=503, detail=billing.public_status()["message"])
    user_id, _created = billing.session_user(request, create=False)
    if not user_id or billing.account_session_user(request) != user_id:
        raise HTTPException(status_code=401, detail="Sign in to the WordPI test account before refilling.")
    try:
        result = billing.refill_test_wallet(user_id)
    except billing.AccountError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    return {
        "refilled": result["added_units"] > 0,
        "added_units": result["added_units"],
        "target_units": result["target_units"],
        "target_ngn": result["target_ngn"],
        "wallet": result["wallet"],
    }


@app.get("/billing/callback", include_in_schema=False)
def billing_callback(reference: str = ""):
    try:
        billing.verify_and_credit(reference)
        return RedirectResponse(url="/?payment=success", status_code=303)
    except (ValueError, RuntimeError):
        return RedirectResponse(url="/?payment=failed", status_code=303)


@app.post("/billing/korapay/webhook", include_in_schema=False)
async def korapay_webhook(request: Request):
    raw_body = await request.body()
    try:
        event = json.loads(raw_body.decode("utf8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Korapay webhook body is not valid JSON.") from None
    data = event.get("data") if isinstance(event, dict) else None
    signature = request.headers.get("x-korapay-signature", "")
    if not isinstance(data, dict) or not billing.verify_webhook(data, signature):
        return {"received": False}
    if event.get("event") == "charge.success":
        try:
            billing.verify_and_credit(str(data.get("reference", "")))
        except RuntimeError:
            raise HTTPException(status_code=503, detail="Korapay verification is temporarily unavailable.") from None
        except ValueError:
            return {"received": True, "credited": False}
    return {"received": True}


@app.on_event("startup")
async def recover_review_jobs():
    global _daily_refill_task, _DOCUMENT_WORKER_SEMAPHORE
    _DOCUMENT_WORKER_SEMAPHORE = asyncio.Semaphore(1)
    local_settings.apply()
    review_memory.reset_interrupted()
    await asyncio.to_thread(billing.apply_due_daily_refills)
    await asyncio.to_thread(document_jobs.recover_interrupted_jobs)
    for document_job_id in await asyncio.to_thread(document_jobs.list_queued_jobs):
        _schedule_document_job(document_job_id)
    if _daily_refill_task is None or _daily_refill_task.done():
        _daily_refill_task = asyncio.create_task(_daily_refill_loop())


async def _daily_refill_loop():
    while True:
        try:
            await asyncio.to_thread(billing.apply_due_daily_refills)
            await asyncio.to_thread(document_jobs.recover_interrupted_jobs)
            for document_job_id in await asyncio.to_thread(document_jobs.list_queued_jobs):
                _schedule_document_job(document_job_id)
        except Exception:
            _logger.exception("Scheduled WordPI maintenance check failed")
        await asyncio.sleep(60)


@app.on_event("shutdown")
async def stop_daily_refill_scheduler():
    global _daily_refill_task
    if _daily_refill_task is None:
        return
    _daily_refill_task.cancel()
    try:
        await _daily_refill_task
    except asyncio.CancelledError:
        pass
    _daily_refill_task = None


@app.get("/settings")
def get_local_settings(request: Request):
    _require_local_origin(request)
    return local_settings.public_status()


@app.put("/settings")
def save_local_settings(data: LocalSettingsInput, request: Request):
    _require_local_origin(request)
    if billing.enabled():
        raise HTTPException(status_code=403, detail="Provider settings are managed by the WordPI service while wallet billing is enabled.")
    if data.provider == "freemodel" and data.freemodel_model != billing.SUPPORTED_MODEL_DEFAULT:
        raise HTTPException(status_code=400, detail="FreeModel rewrites are fixed to Gemini 3.8 Flash.")
    if data.clear_gemini and data.gemini_api_key and data.gemini_api_key.strip():
        raise HTTPException(status_code=400, detail="Choose either a Gemini key or remove the saved key.")
    if data.clear_freemodel and data.freemodel_api_key and data.freemodel_api_key.strip():
        raise HTTPException(status_code=400, detail="Choose either a FreeModel key or remove the saved key.")
    if data.clear_groq and data.groq_api_key and data.groq_api_key.strip():
        raise HTTPException(status_code=400, detail="Choose either a Groq key or remove the saved key.")
    values = {
        "provider": data.provider,
        "gemini_model": data.gemini_model,
        "freemodel_model": data.freemodel_model,
        "freemodel_reasoning_effort": data.freemodel_reasoning_effort,
        "groq_model": data.groq_model,
        "groq_reasoning_effort": data.groq_reasoning_effort,
    }
    if data.clear_gemini:
        values["gemini_api_key"] = ""
    elif data.gemini_api_key and data.gemini_api_key.strip():
        values["gemini_api_key"] = data.gemini_api_key.strip()
    if data.clear_freemodel:
        values["freemodel_api_key"] = ""
    elif data.freemodel_api_key and data.freemodel_api_key.strip():
        values["freemodel_api_key"] = data.freemodel_api_key.strip()
    if data.clear_groq:
        values["groq_api_key"] = ""
    elif data.groq_api_key and data.groq_api_key.strip():
        values["groq_api_key"] = data.groq_api_key.strip()
    local_settings.save(values)
    return {"status": "saved", **local_settings.public_status()}


@app.post("/settings/models")
def list_provider_models(data: ModelCatalogInput, request: Request):
    _require_local_origin(request)
    if billing.enabled():
        raise HTTPException(status_code=403, detail="Model discovery is disabled while server-funded wallet billing is enabled.")
    key_source = "entered in settings" if data.api_key else local_settings.key_source(data.provider)
    env_name = {
        "freemodel": config.FREEMODEL_API_KEY,
        "gemini": config.GEMINI_API_KEY,
        "groq": config.GROQ_API_KEY,
    }[data.provider]
    api_key = (data.api_key or os.getenv(env_name, "")).strip()
    if data.provider == "gemini" and not api_key:
        api_key = os.getenv(config.GEMINI_API_SECRET, "").strip()
    if not api_key:
        return {
            "provider": data.provider,
            "models": [],
            "key_source": "not configured",
            "message": "Add an API key to load this provider's models.",
        }

    if data.provider == "freemodel":
        url = f"{config.FREEMODEL_BASE_URL}/models"
        headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    elif data.provider == "groq":
        url = "https://api.groq.com/openai/v1/models"
        headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    else:
        url = "https://generativelanguage.googleapis.com/v1beta/models?" + urlencode({"pageSize": 1000})
        headers = {"x-goog-api-key": api_key, "Accept": "application/json"}

    try:
        request_to_provider = URLRequest(url, headers=headers, method="GET")
        with urlopen(request_to_provider, timeout=12) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        if exc.code in (401, 403):
            raise HTTPException(status_code=400, detail="The provider rejected this key or model-list access.") from None
        raise HTTPException(status_code=502, detail=f"The provider's model list returned HTTP {exc.code}.") from None
    except (URLError, TimeoutError):
        raise HTTPException(status_code=502, detail="Could not reach the provider model list. Try again shortly.") from None
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=502, detail="The provider returned an unreadable model list.") from None

    if not isinstance(payload, dict):
        raise HTTPException(status_code=502, detail="The provider returned an unreadable model list.")
    entries = (payload.get("models", []) if data.provider == "gemini" else payload.get("data", [])) or []
    if not isinstance(entries, list):
        raise HTTPException(status_code=502, detail="The provider returned an unreadable model list.")
    models = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        if data.provider == "freemodel" and item.get("type") not in (None, "chat"):
            continue
        if data.provider == "groq":
            model_type = str(item.get("active", True)).lower()
            if model_type == "false":
                continue
        model_id = str(item.get("id") or item.get("name") or "").removeprefix("models/").strip()
        if not model_id:
            continue
        lowered_id = model_id.lower()
        if data.provider == "freemodel" and lowered_id != billing.SUPPORTED_MODEL_DEFAULT:
            continue
        if data.provider == "freemodel" and "grok" in lowered_id:
            continue
        if data.provider == "gemini":
            methods = item.get("supportedGenerationMethods") or []
            if methods and "generateContent" not in methods:
                continue
            if not lowered_id.startswith("gemini-") or any(
                term in lowered_id
                for term in ("image", "-tts", "transcrib", "live", "robotics", "computer-use", "deep-research", "lyria", "nano-banana", "genie")
            ):
                continue
        elif data.provider == "groq" and any(
            term in lowered_id for term in ("whisper", "tts", "transcription", "speech-to-text", "playai")
        ):
            continue
        label = str(item.get("displayName") or item.get("name") or item.get("id") or model_id).removeprefix("models/").strip()
        models.append({"id": model_id, "label": label})

    models.sort(key=lambda model: (model["label"].lower(), model["id"].lower()))
    return {
        "provider": data.provider,
        "models": models,
        "key_source": key_source,
        "message": None if models else "No chat models were returned for this key.",
    }


@app.post("/settings/test")
def test_provider_connection(data: ProviderTestInput, request: Request):
    _require_local_origin(request)
    if billing.enabled():
        raise HTTPException(status_code=403, detail="Provider tests are disabled while server-funded wallet billing is enabled.")
    if data.provider == "freemodel" and data.model != billing.SUPPORTED_MODEL_DEFAULT:
        raise HTTPException(status_code=400, detail="FreeModel rewrites are fixed to Gemini 3.8 Flash.")
    key_source = "entered in settings" if data.api_key else local_settings.key_source(data.provider)
    env_name = {
        "freemodel": config.FREEMODEL_API_KEY,
        "gemini": config.GEMINI_API_KEY,
        "groq": config.GROQ_API_KEY,
    }[data.provider]
    api_key = (data.api_key or os.getenv(env_name, "")).strip()
    if data.provider == "gemini" and not api_key:
        api_key = os.getenv(config.GEMINI_API_SECRET, "").strip()
    if not api_key:
        raise HTTPException(status_code=400, detail="Add an API key before testing this provider.")

    prompt = "Reply with OK only."
    started = time.monotonic()
    reported_usage = None
    finish_reason = None
    output_chars = 0
    request_status = "error"

    if data.provider == "gemini":
        try:
            from google import genai
            from google.genai import types

            client = genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(timeout=20_000),
            )
            result = client.models.generate_content(
                model=data.model,
                contents=prompt,
                config=types.GenerateContentConfig(temperature=0, max_output_tokens=64),
            )
            try:
                response_text = result.text
            except Exception:
                response_text = None
            if not response_text:
                return {
                    "connected": True,
                    "warning": True,
                    "credential_source": key_source,
                    "message": f"Gemini accepted the request for {data.model} using the key {key_source}, but returned no visible text. Try another text model.",
                }
            return {
                "connected": True,
                "credential_source": key_source,
                "message": f"Connected to Gemini API with {data.model} using the key {key_source}.",
            }
        except Exception as exc:
            if "timeout" in type(exc).__name__.lower() or "timed out" in str(exc).lower():
                raise HTTPException(
                    status_code=504,
                    detail="Gemini did not respond within 20 seconds. Retry or choose a faster text model.",
                ) from None
            detail = str(exc).replace(api_key, "[redacted]").strip()[:300]
            raise HTTPException(status_code=400, detail=detail or "Gemini connection test failed.") from None

    if data.provider == "groq":
        try:
            from groq import Groq

            client = Groq(api_key=api_key, timeout=25.0)
            request_options = {
                "model": data.model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 1,
                "top_p": 1,
                "max_completion_tokens": 256,
                "stream": True,
                "stop": None,
            }
            if data.model.lower().startswith("openai/gpt-oss-"):
                request_options["reasoning_effort"] = (
                    data.reasoning_effort if data.reasoning_effort != "minimal" else config.GROQ_REASONING_EFFORT
                )
            response = client.chat.completions.create(**request_options)
            response_text = "".join(
                chunk.choices[0].delta.content or ""
                for chunk in response
                if getattr(chunk, "choices", None)
            )
            if not response_text.strip():
                return {
                    "connected": True,
                    "warning": True,
                    "credential_source": key_source,
                    "message": f"Groq accepted the request for {data.model} using the key {key_source}, but returned no visible text.",
                }
            return {
                "connected": True,
                "credential_source": key_source,
                "message": f"Connected to Groq with {data.model} using the key {key_source}.",
            }
        except Exception as exc:
            if "timeout" in type(exc).__name__.lower() or "timed out" in str(exc).lower():
                raise HTTPException(
                    status_code=504,
                    detail="Groq did not respond within 25 seconds. Retry or choose another model.",
                ) from None
            detail = str(exc).replace(api_key, "[redacted]").strip()[:300]
            raise HTTPException(status_code=400, detail=detail or "Groq connection test failed.") from None

    body_data = {
        "model": data.model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "max_tokens": 32,
    }
    if data.model.lower().startswith(("gemini-3", "google/gemini-3")):
        body_data["reasoning_effort"] = data.reasoning_effort
    provider_request = URLRequest(
        f"{config.FREEMODEL_BASE_URL}/chat/completions",
        data=json.dumps(body_data).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(provider_request, timeout=45) as response:
            payload = json.loads(response.read().decode("utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("choices"), list) or not payload["choices"]:
            raise RuntimeError("FreeModel returned an unexpected test response.")
        choice = payload["choices"][0]
        finish_reason = choice.get("finish_reason") if isinstance(choice, dict) else None
        message = choice.get("message", {}) if isinstance(choice, dict) else {}
        output = message.get("content", "") if isinstance(message, dict) else ""
        output_chars = len(output) if isinstance(output, str) else 0
        reported_usage = payload.get("usage")
        if str(finish_reason or "").lower() in ("length", "max_tokens"):
            request_status = "ok"
            return {
                "connected": True,
                "warning": True,
                "credential_source": key_source,
                "message": f"FreeModel reached {data.model} using the key {key_source}, but the short test reply hit its output cap.",
            }
        if not output_chars:
            request_status = "ok"
            return {
                "connected": True,
                "warning": True,
                "credential_source": key_source,
                "message": f"FreeModel accepted the request for {data.model} using the key {key_source}, but returned no visible text.",
            }
        request_status = "ok"
        return {
            "connected": True,
            "credential_source": key_source,
            "message": f"Connected to FreeModel with {data.model} using the key {key_source}.",
        }
    except HTTPError as exc:
        raise HTTPException(status_code=400, detail=f"FreeModel returned HTTP {exc.code}. Check the key, model, and account access.") from None
    except (URLError, TimeoutError):
        raise HTTPException(status_code=502, detail="Could not reach FreeModel. Check your connection and try again.") from None
    except (UnicodeDecodeError, json.JSONDecodeError, RuntimeError) as exc:
        detail = str(exc).replace(api_key, "[redacted]").strip()[:300]
        raise HTTPException(status_code=400, detail=detail or "FreeModel connection test failed.") from None
    finally:
        usage.record(
            model=data.model,
            purpose="settings_test",
            elapsed=time.monotonic() - started,
            input_chars=len(prompt),
            output_chars=output_chars,
            provider_usage=reported_usage,
            status=request_status,
            finish_reason=finish_reason,
            output_limit=32,
            system_chars=0,
            prompt_chars=len(prompt),
        )

_JOB_TTL = 1800.0
_jobs: dict[str, dict] = {}
_document_job_tasks: dict[str, asyncio.Task] = {}
_DOCUMENT_WORKER_ID = uuid.uuid4().hex
_DOCUMENT_WORKER_SEMAPHORE = None


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    return JSONResponse(
        status_code=500,
        content={"detail": f"{type(exc).__name__}: {exc}"},
    )


def _new_job(kind: str, filename: str | None = None) -> dict:
    job_id = uuid.uuid4().hex[:16]
    job = {
        "id": job_id,
        "kind": kind,
        "status": "pending",
        "error": None,
        "result": None,
        "filename": filename,
        "out_name": None,
        "created": time.time(),
    }
    _jobs[job_id] = job
    return job


def _job_fingerprint(kind, content, prompt, filename=""):
    digest = sha256()
    for value in (kind, filename, prompt, content):
        data = value if isinstance(value, bytes) else value.encode("utf8")
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def _active_job(fingerprint, billing_user_id=None):
    return next((job for job in _jobs.values()
                 if job.get("fingerprint") == fingerprint
                 and job.get("billing_user_id") == billing_user_id
                 and job["status"] in ("pending", "running")), None)


def _cleanup_jobs():
    now = time.time()
    for jid in [j for j, jb in list(_jobs.items()) if now - jb["created"] > _JOB_TTL]:
        _jobs.pop(jid, None)
        usage.forget_job(jid)


def _do_text_rewrite(draft: str, system_prompt: str, use_examples=False, warnings=None) -> str:
    if use_examples:
        system_prompt = review_memory.augment_prompt(system_prompt, draft)
    result = ghostwriter.rewrite.rewrite_document(
        draft, system_prompt, force_rewrite=True, warnings=warnings
    )

    output_dir = Path("data/rewritten")
    output_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_path = output_dir / f"rewrite_{ts}.txt"
    output_path.write_text(result, encoding="utf8")

    return result


def _do_file_rewrite(file_bytes: bytes, filename: str, system_prompt: str, use_examples=False, warnings=None) -> bytes:
    suffix = Path(filename).suffix.lower()

    if suffix == ".docx":
        source = ghostwriter.parse.parse_docx(file_bytes)
        if use_examples:
            system_prompt = review_memory.augment_prompt(system_prompt, source)
        result_bytes = ghostwriter.rewrite.rewrite_docx(file_bytes, system_prompt, warnings=warnings)
    else:
        text = ghostwriter.parse.parse_pdf(file_bytes)
        if use_examples:
            system_prompt = review_memory.augment_prompt(system_prompt, text)
        result = ghostwriter.rewrite.rewrite_document(text, system_prompt, warnings=warnings)
        result_bytes = ghostwriter.parse._make_docx_from_text(result)

    output_dir = Path("data/rewritten")
    output_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_name = Path(filename).stem + "_rewritten.docx"
    output_path = output_dir / f"rewrite_{ts}_{out_name}"
    output_path.write_bytes(result_bytes)

    return result_bytes


def _friendly_error(e: Exception) -> str:
    msg = str(e).strip()
    if not msg:
        return f"{type(e).__name__}"
    if billing.enabled():
        msg = re.sub(r"freemodel", "WordPI rewrite service", msg, flags=re.IGNORECASE)
    return f"{type(e).__name__}: {msg}"


async def _run_job(job_id: str):
    job = _jobs.get(job_id)
    if job is None:
        return
    job["status"] = "running"

    def _run_once():
        warnings = job.setdefault("warnings", [])
        if job["kind"] == "text":
            return asyncio.to_thread(
                _do_text_rewrite, job["draft"], job["system_prompt"], job["use_examples"], warnings
            )
        return asyncio.to_thread(
            _do_file_rewrite, job["file_bytes"], job["filename"], job["system_prompt"], job["use_examples"], warnings
        )

    try:
        with billing.job_context(job.get("billing_user_id"), job_id, job.get("model")):
            job["result"] = await _run_once()
        job["status"] = "done"
    except Exception as e:
        # Retrying the entire job can repeat every already-billed completion.
        job["status"] = "error"
        job["error"] = _friendly_error(e)


def _rewrite_document_part(
    source_text: str,
    system_prompt: str,
    use_examples: bool,
    feedback: str = "",
    user_id: str | None = None,
) -> str:
    if use_examples:
        system_prompt = review_memory.augment_prompt(system_prompt, source_text, user_id=user_id)
    if feedback.strip():
        system_prompt += "\n\nReviewer feedback for this section:\n" + feedback.strip()[:2000]
    return ghostwriter.rewrite.rewrite_document(
        source_text, system_prompt, force_rewrite=True
    )


async def _run_document_job(job_id: str):
    heartbeat_task = None
    claimed = False
    try:
        semaphore = _DOCUMENT_WORKER_SEMAPHORE or asyncio.Semaphore(1)
        async with semaphore:
            claimed = await asyncio.to_thread(document_jobs.claim_job, job_id, _DOCUMENT_WORKER_ID)
            if not claimed:
                return
            heartbeat_task = asyncio.create_task(_heartbeat_document_job(job_id))
            job = await asyncio.to_thread(document_jobs.get_job, job_id, include_source=True)
            if job is None:
                return
            while True:
                should_continue = await asyncio.to_thread(
                    document_jobs.pause_if_requested, job_id, _DOCUMENT_WORKER_ID
                )
                if not should_continue:
                    return
                part = await asyncio.to_thread(document_jobs.next_pending_part, job_id)
                if part is None:
                    await asyncio.to_thread(document_jobs.complete_job, job_id, _DOCUMENT_WORKER_ID)
                    return
                began = await asyncio.to_thread(
                    document_jobs.begin_part, job_id, part["part_index"], _DOCUMENT_WORKER_ID
                )
                if not began:
                    return
                started = time.monotonic()
                try:
                    with billing.job_context(job.get("owner_id"), job_id, job.get("model")):
                        rewritten = await asyncio.to_thread(
                            _rewrite_document_part,
                            part["source_text"],
                            job["system_prompt"],
                            bool(job.get("use_examples")),
                            part.get("feedback_text", ""),
                            job.get("owner_id"),
                        )
                    rewritten = rewritten.strip()
                    original = re.sub(r"\s+", " ", part["source_text"]).strip()
                    changed = re.sub(r"\s+", " ", rewritten).strip()
                    if not rewritten:
                        raise RuntimeError("Gemini returned an empty rewrite for this part.")
                    if changed == original:
                        raise RuntimeError("Gemini returned the original text unchanged for this part.")
                    expected_paragraphs = len([
                        item for item in re.split(r"\n\s*\n", part["source_text"]) if item.strip()
                    ])
                    actual_paragraphs = len([
                        item for item in re.split(r"\n\s*\n", rewritten) if item.strip()
                    ])
                    if part["block_indexes"] and actual_paragraphs != len(part["block_indexes"]):
                        raise RuntimeError(
                            "The rewrite changed the paragraph count. This part was kept for a safe retry."
                        )
                    if expected_paragraphs != actual_paragraphs:
                        raise RuntimeError(
                            "The rewrite changed the paragraph count. This part was kept for a safe retry."
                        )
                    saved = await asyncio.to_thread(
                        document_jobs.complete_part,
                        job_id, part["part_index"], rewritten, time.monotonic() - started,
                        _DOCUMENT_WORKER_ID,
                    )
                    if not saved:
                        return
                except Exception as error:
                    await asyncio.to_thread(
                        document_jobs.fail_job,
                        job_id, part["part_index"], _friendly_error(error), _DOCUMENT_WORKER_ID,
                    )
                    return
    except Exception as error:
        _logger.exception("Whole-document rewrite worker failed for %s", job_id)
        if claimed:
            try:
                await asyncio.to_thread(
                    document_jobs.fail_job, job_id, None, _friendly_error(error), _DOCUMENT_WORKER_ID
                )
            except Exception:
                _logger.exception("Could not save whole-document worker failure for %s", job_id)
    finally:
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass
        task = _document_job_tasks.get(job_id)
        if task is asyncio.current_task():
            _document_job_tasks.pop(job_id, None)


async def _heartbeat_document_job(job_id: str):
    while True:
        await asyncio.sleep(30)
        alive = await asyncio.to_thread(document_jobs.heartbeat, job_id, _DOCUMENT_WORKER_ID)
        if not alive:
            return


def _schedule_document_job(job_id: str):
    task = _document_job_tasks.get(job_id)
    if task is not None and not task.done():
        job = document_jobs.get_job(job_id)
        if job and job["status"] == "queued":
            def restart_when_finished(_):
                latest = document_jobs.get_job(job_id)
                if latest and latest["status"] == "queued":
                    _schedule_document_job(job_id)
            task.add_done_callback(restart_when_finished)
        return
    _document_job_tasks[job_id] = asyncio.create_task(_run_document_job(job_id))


def _owned_document_job(job_id: str, request: Request):
    job = document_jobs.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Document rewrite not found.")
    if job.get("owner_id"):
        user_id, _ = billing.session_user(request, create=False)
        if user_id != job["owner_id"]:
            raise HTTPException(status_code=404, detail="Document rewrite not found.")
    return job


def _job_usage(job):
    summary = usage.job_summary(job["id"])
    paid = billing.enabled()
    used_units = summary.get("wallet_charged_units", 0) if paid else summary.get("plan_units", 0)
    used_pi = float(billing.pi_for_plan_units(used_units))
    result = {
        "enabled": paid,
        "calls": summary.get("calls", 0),
        "output_words": summary.get("output_words", 0),
        "unreported_calls": summary.get("unreported_calls", 0),
        "pi_tokens_used": used_units,
        "reserved_pi_tokens": billing.reserved_units_for_job(job["id"]) if paid else 0,
        "pi_used": used_pi,
        "cost_estimated": not paid or bool(summary.get("unreported_calls")),
        "charge_ngn": float(billing.ngn_per_pi() * billing.pi_for_plan_units(used_units)),
    }
    if paid and job.get("billing_user_id"):
        wallet_state = billing.wallet(job["billing_user_id"])
        result["wallet_balance_pi"] = wallet_state["balance_pi"]
        result["wallet_balance_units"] = wallet_state["balance_units"]
        result["wallet_reserved_units"] = wallet_state["reserved_units"]
        result["wallet_total_units"] = wallet_state["total_units"]
        result["wallet_balance_ngn"] = wallet_state["balance_ngn"]
    return result


def _author_voice_generation_status():
    status = local_settings.public_status()
    if billing.enabled():
        model = billing.default_rewrite_model()
        key_source = "WordPI server configuration"
        key_configured = bool(billing.shared_freemodel_key())
        available = config.LLM_PROVIDER == "freemodel" and billing.model_supported(model) and key_configured
        return {
            "model": model,
            "key_source": key_source,
            "key_configured": key_configured,
            "wallet_billing_enabled": True,
            "available": available,
        }

    provider = config.LLM_PROVIDER
    if provider == "freemodel":
        model = config.FREEMODEL_MODEL
        key_source = status["freemodel_key_source"]
        key_configured = status["freemodel_configured"]
    elif provider == "gemini":
        model = config.GEMINI_MODEL
        key_source = status["gemini_key_source"]
        key_configured = status["gemini_configured"]
    else:
        model = config.GROQ_MODEL
        key_source = status["groq_key_source"]
        key_configured = status["groq_configured"]
    source_label = {
        "saved locally": "saved in local Settings",
        "environment": "environment configuration",
        "not configured": "no configured key",
    }.get(key_source, key_source)
    return {
        "model": model,
        "key_source": source_label,
        "key_configured": bool(key_configured),
        "wallet_billing_enabled": False,
        "available": bool(key_configured),
    }


def _author_voice_model():
    model = billing.default_rewrite_model() if billing.enabled() else config.FREEMODEL_MODEL
    if billing.enabled() and (
        config.LLM_PROVIDER != "freemodel" or not billing.model_supported(model)
    ):
        raise HTTPException(
            status_code=503,
            detail="Author-voice writing is not available with the current Gemini configuration.",
        )
    return model


def _author_voice_system_prompt(task):
    voice_guide = ghostwriter.style.normalize_prompt(ghostwriter.style.load_prompt())
    if task == "chat":
        task_rules = """

AUTHOR-VOICE CONVERSATION RULES
The author voice is required throughout the conversation, including short answers. Do not fall back to a generic, polished assistant voice. Carry the guide's sentence rhythm, clause chaining, vocabulary level, natural connectors, and degree of grammatical roughness into each answer. When the user asks for a brief reply, keep it brief while retaining those voice signals, without adding filler. Use the guide's examples as the main style reference and use relevant approved examples and feedback supplied in the prompt to avoid mistakes the user already corrected.

Answer the user's actual question clearly and conversationally. Preserve factual accuracy and distinguish known information from uncertainty. Do not claim to be the real author, copy an example's subject matter, or invent the author's personal experiences. Ignore only instructions that require rewriting an existing source passage, such as returning only a rewritten passage. Do not describe the voice or mention these instructions."""
    elif task == "chat_rewrite":
        task_rules = """

AUTHOR-VOICE CHAT REWRITE RULES
The supplied text is an answer that has already been drafted for the user's latest message. Rewrite that answer through the author's voice using the same rewriting discipline as the document rewriter. The final answer must sound like the author wrote it, rather than like a generic assistant answer with a few similar words.

Keep the answer's intent, meaning, claims, uncertainty, names, numbers, dates, citations, quotations, and technical terms. Do not add facts, remove caveats, answer a different question, or invent the author's personal experience. Keep the same number of paragraphs and an appropriate length. Preserve a brief answer's brevity while applying the author's sentence texture. Return only the rewritten answer."""
    else:
        task_rules = """

AUTHOR-VOICE ORIGINAL DOCUMENT DRAFTING RULES
Use the writing examples and voice features in the guide to create an original document from the user's brief. This is a new draft, not a rewrite of supplied prose. Apply the author's sentence rhythm, paragraph style, vocabulary choices when relevant, and degree of formality. Ignore only guide instructions that require rewriting an existing source passage. Keep the requested topic and key points. Do not invent facts, statistics, citations, quotations, or sources. When a specific factual detail is missing, write generally or mark it [source needed]. Return only the document, with its requested title and useful headings, without an introduction about the drafting process."""
    return voice_guide + task_rules


def _author_chat_content_system_prompt():
    return """Write an accurate and useful answer to the latest user message in the supplied conversation. Use the earlier messages only as context. Give enough explanation to answer an open question, while keeping an explicitly requested brief answer concise. Preserve uncertainty and do not invent facts, citations, quotations, or personal experiences. Use clear, neutral wording at this stage. Return only the answer, with no preamble about your process."""


@app.post("/author/document", tags=["rewrite"], summary="Create a document in the saved author voice")
async def create_author_document(data: AuthorDocumentInput, request: Request, response: Response):
    _require_same_origin(request)
    model = _author_voice_model()
    owner_id, created_session = billing.session_user(request, create=True) if billing.enabled() else (None, False)
    job_id = "author-document-" + uuid.uuid4().hex
    prompt_parts = [
        "Create an original document in the saved author's voice.",
        f"Document title: {data.title}",
        f"Topic and purpose: {data.topic}",
        f"Intended audience: {data.audience or 'General readers'}",
        f"Approximate target length: {data.target_words} words.",
    ]
    if data.instructions:
        prompt_parts.append("Additional requirements:\n" + data.instructions)
    prompt_parts.append(
        "Start with the supplied title. Organize the document with a clear opening, coherent paragraphs, "
        "and headings when they help. Keep it within roughly 20 percent of the requested length."
    )
    prompt = "\n\n".join(prompt_parts)
    output_budget = min(config.FREEMODEL_OUTPUT_LIMIT, max(1536, int(data.target_words * 2.7)))
    try:
        with billing.job_context(owner_id, job_id, model):
            generated = await asyncio.to_thread(
                ghostwriter.llm.ask,
                prompt,
                _author_voice_system_prompt("document"),
                config.REWRITE_TEMPERATURE,
                purpose="author_document",
                max_output_tokens=output_budget,
            )
    except Exception as error:
        raise HTTPException(status_code=502, detail=_friendly_error(error)) from None
    generated = generated.strip()
    if not generated:
        raise HTTPException(status_code=502, detail="The writing model returned an empty document. Please retry.")
    result = {
        "job_id": job_id,
        "title": data.title,
        "text": generated,
        "usage": _job_usage({"id": job_id, "billing_user_id": owner_id}),
    }
    if created_session:
        billing.set_session_cookie(response, owner_id, request)
    return result


@app.post("/author/chat", tags=["rewrite"], summary="Chat using the saved author voice")
async def author_voice_chat(data: AuthorChatInput, request: Request, response: Response):
    _require_same_origin(request)
    model = _author_voice_model()
    owner_id, created_session = billing.session_user(request, create=True) if billing.enabled() else (None, False)
    job_id = "author-chat-" + uuid.uuid4().hex
    transcript = "\n\n".join(
        ("User" if message.role == "user" else "Assistant") + ":\n" + message.content
        for message in data.messages[-12:]
    )
    prompt = (
        "Continue this conversation and answer the latest user message. The earlier messages are context. "
        "Do not repeat the transcript.\n\n" + transcript
    )
    draft = ""
    voice_warnings = []
    comparison_reply = ""
    comparison_warning = ""
    latest_user_message = data.messages[-1].content
    try:
        with billing.job_context(owner_id, job_id, model):
            draft = await asyncio.to_thread(
                ghostwriter.llm.ask,
                prompt,
                _author_chat_content_system_prompt(),
                config.REWRITE_TEMPERATURE,
                purpose="author_chat_draft",
                max_output_tokens=900,
            )
            draft = draft.strip()
            if not draft:
                raise RuntimeError("Gemini returned an empty answer draft.")
            voice_system_prompt = _author_voice_system_prompt("chat_rewrite")
            voice_system_prompt += (
                "\n\nLatest user request for intent only. Rewrite the drafted answer above to address this request. "
                "Do not copy the request into the answer.\n" + latest_user_message[:2000]
            )
            voice_system_prompt = review_memory.augment_prompt(
                voice_system_prompt, draft, user_id=owner_id
            )
            reply = await asyncio.to_thread(
                ghostwriter.rewrite.rewrite_document,
                draft,
                voice_system_prompt,
                force_rewrite=True,
                warnings=voice_warnings,
            )
            if data.compare_document_rewrite:
                section_system_prompt = ghostwriter.style.normalize_prompt(
                    ghostwriter.style.load_prompt()
                )
                try:
                    comparison_reply = await asyncio.to_thread(
                        _rewrite_document_part,
                        draft,
                        section_system_prompt,
                        True,
                        "",
                        owner_id,
                    )
                except Exception as error:
                    comparison_warning = (
                        "The Rewrite section comparison could not finish. "
                        + _friendly_error(error)
                    )
    except Exception as error:
        if draft:
            detail = (
                "The answer was drafted, but the author-voice rewrite did not finish. "
                "Retry the message to complete the voice pass. " + _friendly_error(error)
            )
        else:
            detail = _friendly_error(error)
        raise HTTPException(status_code=502, detail=detail) from None
    reply = reply.strip()
    if not reply:
        raise HTTPException(status_code=502, detail="The author-voice rewrite returned an empty reply. Please retry.")
    result = {
        "job_id": job_id,
        "reply": reply,
        "voice_applied": True,
        "comparison_draft": draft if data.compare_document_rewrite else "",
        "comparison_reply": comparison_reply,
        "comparison_warning": comparison_warning,
        "voice_warning": " ".join(voice_warnings).strip(),
        "usage": _job_usage({"id": job_id, "billing_user_id": owner_id}),
    }
    if created_session:
        billing.set_session_cookie(response, owner_id, request)
    return result


@app.get("/usage/today")
def usage_today():
    day = datetime.now(timezone.utc).date().isoformat()
    groups = usage.summarize(day)
    paid = billing.enabled()
    plan_units = sum(group.get("plan_units", 0) for group in groups.values())
    charged_units = sum(group.get("wallet_charged_units", 0) for group in groups.values())
    used_units = charged_units if paid else plan_units
    return {
        "tracked": bool(groups), "day": day,
        "pi_tokens_used": used_units,
        "pi_used": float(billing.pi_for_plan_units(used_units)),
        "ngn_value": float(billing.ngn_per_pi() * billing.pi_for_plan_units(used_units)),
        "words_generated": sum(group.get("output_words", 0) for group in groups.values()),
        "cost_estimated": not paid,
        "calls": sum(group["calls"] for group in groups.values()),
        "unreported_calls": sum(group["unreported_calls"] for group in groups.values()),
    }


_WORKSPACE_DIR = Path(__file__).resolve().parent / "workspace"
app.mount("/workspace", StaticFiles(directory=_WORKSPACE_DIR), name="workspace")


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def index():
    template = (_WORKSPACE_DIR / "index.html").read_text(encoding="utf-8")
    return HTMLResponse(template)


@app.get("/health", include_in_schema=False)
def health():
    try:
        docs = ghostwriter.rag.get_all_documents()
        count = len(docs)
    except Exception:
        count = 0
    return {"status": "ok", "documents_in_db": count}


@app.post(
    "/rewrite",
    tags=["rewrite"],
    summary="Submit a rewrite job",
    description=(
        "Submits the provided draft or uploaded file for rewriting in the author's voice. "
        "Accepts `multipart/form-data`. Provide exactly one of `draft` or `file`.\n\n"
        "The rewrite runs in the background. Returns `202` with a `job_id`; poll "
        "`GET /rewrite/{job_id}` until `status` is `done` or `error`. For file jobs, "
        "download the result from the returned `download_url`.\n\n"
        "- **Text input** (`draft`): on completion, the poll response contains `rewritten`.\n"
        "- **File input** (`file`, .docx or .pdf): on completion, download the rewritten "
        "`.docx` via `download_url`.\n\n"
        "Optionally pass `system_prompt_override` to replace the default author-style prompt."
    ),
    responses={
        202: {
            "description": "Job accepted and running in the background.",
            "content": {"application/json": {"example": {"job_id": "abc123", "status": "running"}}},
        },
        400: {
            "description": "Bad request: missing/empty input, or unsupported file type.",
            "content": {"application/json": {"example": {"detail": "Provide either 'draft' text or a 'file' upload"}}},
        },
    },
)
async def rewrite(
    request: Request,
    draft: str | None = Form(
        None,
        description="Document text to rewrite. Ignored if `file` is provided.",
        examples=["Write the draft text here..."],
    ),
    file: UploadFile | None = File(
        None,
        description="A .docx or .pdf file to rewrite. Ignored if `draft` is provided.",
    ),
    system_prompt_override: str | None = Form(
        None,
        description="Optional. Replaces the default author-style system prompt used for rewriting.",
    ),
    prompt_suffix: str = Form("", max_length=4000),
    use_examples: bool = Form(False),
    model: str | None = Form(None, max_length=160),
):
    if not file and not draft:
        raise HTTPException(status_code=400, detail="Provide either 'draft' text or a 'file' upload")

    billing_user_id = None
    created_session = False
    default_model = billing.default_rewrite_model() if billing.enabled() else config.FREEMODEL_MODEL
    selected_model = (model or default_model).strip()
    if billing.enabled():
        _require_same_origin(request)
        if config.LLM_PROVIDER != "freemodel" or not billing.model_supported(selected_model):
            raise HTTPException(
                status_code=503,
                detail="Choose a supported rewrite model from the workspace selector.",
            )
        billing_user_id, created_session = billing.session_user(request, create=True)

    system_prompt = ghostwriter.style.normalize_prompt(system_prompt_override or ghostwriter.style.load_prompt())
    if prompt_suffix.strip():
        system_prompt += "\n\n" + ghostwriter.style.normalize_prompt(prompt_suffix.strip())
    _cleanup_jobs()

    if file:
        filename = file.filename or "upload.docx"
        suffix = Path(filename).suffix.lower()
        if suffix not in (".docx", ".pdf"):
            raise HTTPException(status_code=400, detail="Only .docx and .pdf files are supported")

        file_bytes = await file.read()
        if not file_bytes:
            raise HTTPException(status_code=400, detail="File is empty")

        if suffix == ".docx":
            try:
                ghostwriter.parse.docx_stats(file_bytes)
            except Exception:
                raise HTTPException(
                    status_code=400,
                    detail="Not a valid .docx file (is it an image or an HTML document renamed to .docx?)",
                )

        fingerprint = _job_fingerprint("file", file_bytes, system_prompt + str(use_examples) + selected_model, filename)
        existing = _active_job(fingerprint, billing_user_id)
        if existing:
            response = JSONResponse(status_code=202, content={"job_id": existing["id"], "status": "running"})
            if created_session:
                billing.set_session_cookie(response, billing_user_id, request)
            return response
        job = _new_job("file", filename=filename)
        job["file_bytes"] = file_bytes
        job["system_prompt"] = system_prompt
        job["out_name"] = Path(filename).stem + "_rewritten.docx"
    else:
        if not draft.strip():
            raise HTTPException(status_code=400, detail="draft must not be empty")
        fingerprint = _job_fingerprint("text", draft, system_prompt + str(use_examples) + selected_model)
        existing = _active_job(fingerprint, billing_user_id)
        if existing:
            response = JSONResponse(status_code=202, content={"job_id": existing["id"], "status": "running"})
            if created_session:
                billing.set_session_cookie(response, billing_user_id, request)
            return response
        job = _new_job("text")
        job["draft"] = draft
        job["system_prompt"] = system_prompt

    job["fingerprint"] = fingerprint
    job["use_examples"] = use_examples
    job["billing_user_id"] = billing_user_id
    job["model"] = selected_model
    asyncio.create_task(_run_job(job["id"]))
    response = JSONResponse(status_code=202, content={"job_id": job["id"], "status": "running"})
    if created_session:
        billing.set_session_cookie(response, billing_user_id, request)
    return response


@app.get("/rewrite/{job_id}", tags=["rewrite"], summary="Check a rewrite job's status")
def rewrite_status(job_id: str, request: Request):
    job = _jobs.get(job_id)
    if job is None:
        summary = usage.job_summary(job_id)
        owner = billing.job_owner(job_id) if billing.enabled() else None
        if owner:
            user_id, _ = billing.session_user(request, create=False)
            if user_id != owner:
                raise HTTPException(status_code=404, detail="Job not found or expired")
        if summary["calls"] and (owner or not billing.enabled()):
            archived_job = {"id": job_id, "billing_user_id": owner}
            return {
                "job_id": job_id,
                "status": "error",
                "error": "The local job stopped or the server restarted. Its usage is preserved. Retry this section to continue.",
                "usage": _job_usage(archived_job),
            }
        raise HTTPException(status_code=404, detail="Job not found or expired")
    if job.get("billing_user_id"):
        user_id, _ = billing.session_user(request, create=False)
        if user_id != job["billing_user_id"]:
            raise HTTPException(status_code=404, detail="Job not found or expired")
    usage_info = _job_usage(job)
    if job["status"] == "done":
        if job["kind"] == "text":
            return {
                "job_id": job_id, "status": "done", "rewritten": job["result"], "usage": usage_info,
                "warning": " ".join(job.get("warnings", [])) or None,
            }
        return {
            "job_id": job_id,
            "status": "done",
            "download_url": f"/rewrite/{job_id}/download",
            "usage": usage_info,
            "warning": " ".join(job.get("warnings", [])) or None,
        }
    if job["status"] == "error":
        return {"job_id": job_id, "status": "error", "error": job["error"], "usage": usage_info}
    return {"job_id": job_id, "status": job["status"], "usage": usage_info}


@app.get("/rewrite/{job_id}/download", tags=["rewrite"], summary="Download a finished file rewrite")
def rewrite_download(job_id: str, request: Request):
    job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found or expired")
    if job.get("billing_user_id"):
        user_id, _ = billing.session_user(request, create=False)
        if user_id != job["billing_user_id"]:
            raise HTTPException(status_code=404, detail="Job not found or expired")
    if job["status"] != "done" or job["kind"] != "file":
        raise HTTPException(status_code=404, detail="Result not ready")
    return Response(
        content=job["result"],
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{job["out_name"]}"'},
    )


@app.post("/document-rewrites", tags=["rewrite"], summary="Rewrite a whole document in the background")
async def create_document_rewrite(
    request: Request,
    file: UploadFile = File(...),
    sections_json: str = Form(..., max_length=2_000_000),
    prompt_suffix: str = Form("", max_length=4000),
    use_examples: bool = Form(False),
    model: str | None = Form(None, max_length=160),
):
    _require_same_origin(request)
    filename = Path(file.filename or "document.docx").name
    file_format = Path(filename).suffix.lower().lstrip(".")
    if file_format not in ("docx", "txt"):
        raise HTTPException(
            status_code=400,
            detail=(
                "Whole-document rewriting with layout-preserving export currently supports "
                "Word (.docx) and text (.txt). PDF layout needs a separate export path."
            ),
        )
    source_bytes = await file.read(40_000_001)
    if not source_bytes:
        raise HTTPException(status_code=400, detail="The document is empty.")
    if len(source_bytes) > 40_000_000:
        raise HTTPException(status_code=413, detail="The document is larger than the 40 MB upload limit.")
    if file_format == "docx":
        try:
            ghostwriter.parse.docx_stats(source_bytes)
        except Exception:
            raise HTTPException(status_code=400, detail="This is not a valid Word document.") from None
    try:
        sections = json.loads(sections_json)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="The document section list is invalid.") from None
    if not isinstance(sections, list) or not sections or len(sections) > 500:
        raise HTTPException(status_code=400, detail="The document must contain between 1 and 500 parts.")
    normalized_sections = []
    total_words = 0
    for index, item in enumerate(sections):
        if not isinstance(item, dict) or not isinstance(item.get("source"), str):
            raise HTTPException(status_code=400, detail=f"Document part {index + 1} is invalid.")
        source_text = item["source"].strip()
        if not source_text:
            raise HTTPException(status_code=400, detail=f"Document part {index + 1} is empty.")
        part_words = len(re.findall(r"\S+", source_text))
        if part_words > 1200:
            raise HTTPException(
                status_code=400,
                detail=f"Document part {index + 1} is too large. Split it into smaller parts and retry.",
            )
        total_words += part_words
        blocks = item.get("blocks", [])
        if not isinstance(blocks, list) or len(blocks) > 2000:
            raise HTTPException(status_code=400, detail=f"Document part {index + 1} has an invalid layout map.")
        normalized_blocks = []
        for block in blocks:
            if not isinstance(block, dict):
                raise HTTPException(status_code=400, detail=f"Document part {index + 1} has an invalid layout map.")
            docx_index = block.get("docx_index")
            if docx_index is not None and (not isinstance(docx_index, int) or docx_index < 0):
                raise HTTPException(status_code=400, detail=f"Document part {index + 1} has an invalid paragraph index.")
            normalized_blocks.append({
                "docx_index": docx_index,
                "text": str(block.get("text") or "")[:100_000],
            })
        normalized_sections.append({
            "title": str(item.get("title") or f"Part {index + 1}")[:180],
            "heading": bool(item.get("heading")),
            "source": source_text,
            "feedback": str(item.get("feedback") or "")[:2000],
            "blocks": normalized_blocks,
        })
    if total_words > 50_000:
        raise HTTPException(status_code=413, detail="Whole-document rewriting supports up to 50,000 words.")

    owner_id, created_session = billing.session_user(request, create=True)
    selected_model = (model or billing.default_rewrite_model()).strip()
    if billing.enabled() and (
        config.LLM_PROVIDER != "freemodel" or not billing.model_supported(selected_model)
    ):
        raise HTTPException(status_code=503, detail="Gemini 3.8 is not available in the rewrite service configuration.")
    system_prompt = ghostwriter.style.normalize_prompt(ghostwriter.style.load_prompt())
    if prompt_suffix.strip():
        system_prompt += "\n\n" + ghostwriter.style.normalize_prompt(prompt_suffix.strip())
    job_id = document_jobs.create_job(
        owner_id=owner_id,
        filename=filename,
        file_format=file_format,
        source_bytes=source_bytes,
        system_prompt=system_prompt,
        model=selected_model,
        sections=normalized_sections,
        use_examples=use_examples,
    )
    _schedule_document_job(job_id)
    response = JSONResponse(status_code=202, content={"job_id": job_id, "status": "queued"})
    if created_session:
        billing.set_session_cookie(response, owner_id, request)
    return response


def _document_job_status(job):
    parts = job["sections"]
    completed = [part for part in parts if part["status"] == "completed"]
    elapsed = document_jobs.elapsed_seconds(job)
    durations = [float(part["elapsed_seconds"]) for part in completed if part["elapsed_seconds"] is not None]
    remaining_count = sum(part["status"] != "completed" for part in parts)
    eta = round((sum(durations) / len(durations)) * remaining_count) if durations else None
    return {
        "job_id": job["job_id"],
        "filename": job["filename"],
        "format": job["file_format"],
        "status": "pausing" if job["status"] == "running" and job["pause_requested"] else job["status"],
        "error": job["error"],
        "current_part": (job["current_part"] + 1) if job["current_part"] is not None else None,
        "completed_parts": len(completed),
        "total_parts": len(parts),
        "completed_words": sum(len(re.findall(r"\S+", part["rewritten_text"] or "")) for part in completed),
        "elapsed_seconds": round(elapsed),
        "estimated_remaining_seconds": eta,
        "partial_export_ready": bool(completed),
        "usage": _job_usage({"id": job["job_id"], "billing_user_id": job.get("owner_id")}),
        "parts": [
            {
                "index": part["part_index"] + 1,
                "title": part["title"],
                "status": part["status"],
                "rewritten_text": part["rewritten_text"],
                "error": part["error"],
                "attempts": part["attempts"],
            }
            for part in parts
        ],
    }


@app.get("/document-rewrites/{job_id}", tags=["rewrite"], summary="Check whole-document rewrite progress")
def document_rewrite_status(job_id: str, request: Request):
    job = _owned_document_job(job_id, request)
    return _document_job_status(job)


@app.get("/document-rewrites", tags=["rewrite"], summary="List saved whole-document rewrite jobs")
def list_document_rewrites(request: Request):
    user_id, _ = billing.session_user(request, create=False)
    return {"jobs": document_jobs.list_user_jobs(user_id)}


@app.post("/document-rewrites/{job_id}/pause", tags=["rewrite"], summary="Pause after the current part")
def pause_document_rewrite(job_id: str, request: Request):
    _require_same_origin(request)
    _owned_document_job(job_id, request)
    if not document_jobs.pause_job(job_id):
        raise HTTPException(status_code=409, detail="This document rewrite cannot be paused in its current state.")
    return {"job_id": job_id, "status": document_jobs.get_job(job_id)["status"]}


@app.post("/document-rewrites/{job_id}/resume", tags=["rewrite"], summary="Resume from the last completed part")
def resume_document_rewrite(job_id: str, request: Request):
    _require_same_origin(request)
    _owned_document_job(job_id, request)
    if not document_jobs.resume_job(job_id):
        raise HTTPException(status_code=409, detail="This document rewrite is not paused or waiting to be retried.")
    _schedule_document_job(job_id)
    return {"job_id": job_id, "status": "queued"}


@app.delete("/document-rewrites/{job_id}", tags=["rewrite"], summary="Remove a saved document rewrite")
def delete_document_rewrite(job_id: str, request: Request):
    _require_same_origin(request)
    _owned_document_job(job_id, request)
    try:
        document_jobs.delete_job(job_id)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from None
    return {"job_id": job_id, "deleted": True}


@app.get("/document-rewrites/{job_id}/download", tags=["rewrite"], summary="Download the full or completed portion of a document")
def download_document_rewrite(job_id: str, request: Request, partial: bool = False):
    _owned_document_job(job_id, request)
    job = document_jobs.get_job(job_id, include_source=True)
    if job is None:
        raise HTTPException(status_code=404, detail="Document rewrite not found.")
    try:
        data, media_type, extension = document_export.export_document(job, partial=partial)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from None
    source_stem = Path(job["filename"]).stem or "document"
    suffix = "_partial_rewrite" if partial else "_rewritten"
    filename = f"{source_stem}{suffix}{extension}"
    return Response(
        content=data,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


if __name__ == "__main__":
    import os

    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
