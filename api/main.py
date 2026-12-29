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
from ghostwriter import billing, config, local_settings, review_memory, usage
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
    global _daily_refill_task
    local_settings.apply()
    review_memory.reset_interrupted()
    await asyncio.to_thread(billing.apply_due_daily_refills)
    if _daily_refill_task is None or _daily_refill_task.done():
        _daily_refill_task = asyncio.create_task(_daily_refill_loop())


async def _daily_refill_loop():
    while True:
        try:
            await asyncio.to_thread(billing.apply_due_daily_refills)
        except Exception:
            _logger.exception("Scheduled WordPI wallet refill check failed")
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


if __name__ == "__main__":
    import os

    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
