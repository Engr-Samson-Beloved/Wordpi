import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

from . import config

_groq_clients: dict[str, object] = {}
_gemini_clients: dict[str, object] = {}

_client_lock = threading.Lock()


class FreeModelTransientError(RuntimeError):
    """A provider response that is safe to retry after a short delay."""


def _get_groq_client(api_key: str | None = None):
    api_key = (api_key or os.getenv(config.GROQ_API_KEY, "")).strip()
    if not api_key:
        raise RuntimeError("No GROQ_API_KEY set")
    if api_key not in _groq_clients:
        with _client_lock:
            if api_key not in _groq_clients:
                from groq import Groq

                _groq_clients[api_key] = Groq(api_key=api_key)
    return _groq_clients[api_key]


def get_client():
    keys = _api_keys()
    if config.LLM_PROVIDER == "gemini" and keys:
        return _get_gemini_client(keys[0])
    return _get_groq_client()


def _api_keys():
    keys = []
    for name in (config.GEMINI_API_SECRET, config.GEMINI_API_KEY):
        value = os.getenv(name, "").strip()
        if value:
            keys.append(value)
    return keys


def _get_gemini_client(api_key: str):
    if api_key not in _gemini_clients:
        with _client_lock:
            if api_key not in _gemini_clients:
                from google import genai

                _gemini_clients[api_key] = genai.Client(api_key=api_key)
    return _gemini_clients[api_key]


def _retry_delay(message: str) -> float:
    m = re.search(r"(?:retry|try again) in ([\d.]+)s", message, re.IGNORECASE)
    return float(m.group(1)) if m else 15.0


def _is_quota_error(e: Exception) -> bool:
    msg = str(e)
    return "429" in msg or "RESOURCE_EXHAUSTED" in msg


def _is_retryable_quota(e: Exception) -> bool:
    msg = str(e)
    return "429" in msg and "perminute" in msg.lower()


def _is_connection_error(e: Exception) -> bool:
    name = type(e).__name__
    return any(
        t in name
        for t in ("Connect", "Timeout", "Protocol", "RemoteProtocol", "Network", "Unavailable")
    ) or "disconnected" in str(e).lower()


def _is_model_unavailable(e: Exception) -> bool:
    msg = str(e)
    return "404" in msg or "NOT_FOUND" in msg


def _is_overloaded(e: Exception) -> bool:
    msg = str(e)
    return "503" in msg or "UNAVAILABLE" in msg


def _is_server_error(e: Exception) -> bool:
    msg = str(e)
    return "500" in msg or "INTERNAL" in msg


def _is_fallback_error(e: Exception) -> bool:
    return _is_model_unavailable(e) or _is_server_error(e)


def _groq_available() -> bool:
    return bool(os.getenv(config.GROQ_API_KEY))


def _gemini_generate(api_key: str, model: str, prompt: str, system_prompt: str, temperature: float) -> str:
    from google.genai import types

    client = _get_gemini_client(api_key)
    response = client.models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=temperature,
        ),
    )
    return response.text.strip()


DEFAULT_GEMINI_MODELS = [
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3-flash-preview",
]


def _available_models():
    raw = os.environ.get("GEMINI_MODELS", "")
    if raw:
        return [m.strip() for m in raw.split(",") if m.strip()]
    return [config.GEMINI_MODEL] + [m for m in DEFAULT_GEMINI_MODELS if m != config.GEMINI_MODEL]


def _ask_gemini(prompt: str, system_prompt: str, temperature: float) -> str:
    keys = _api_keys()
    if not keys:
        raise RuntimeError("No GEMINI_API_KEY set")
    last_err = None
    deadline = time.monotonic() + 150.0
    for model in _available_models():
        if time.monotonic() >= deadline:
            break
        for api_key in keys:
            try:
                return _ask_gemini_with_key(
                    api_key, model, prompt, system_prompt, temperature, deadline
                )
            except Exception as e:
                last_err = e
    if last_err is not None:
        raise last_err
    raise RuntimeError("No Gemini key/model available")


def _ask_gemini_with_key(
    api_key: str,
    model: str,
    prompt: str,
    system_prompt: str,
    temperature: float,
    deadline: float | None = None,
) -> str:
    last_err = None
    attempts = 3
    budget = 55.0
    start = time.monotonic()

    def _remaining() -> float:
        left = budget - (time.monotonic() - start)
        if deadline is not None:
            left = min(left, deadline - time.monotonic())
        return left

    for attempt in range(attempts):
        if _remaining() <= 0:
            break
        try:
            return _gemini_generate(api_key, model, prompt, system_prompt, temperature)
        except Exception as e:
            msg = str(e)
            if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
                last_err = e
                if "quota" in msg.lower() and "billing" in msg.lower():
                    if _is_retryable_quota(e):
                        delay = min(_retry_delay(msg), 10.0)
                        if 0 < delay < _remaining():
                            time.sleep(delay)
                            continue
                    break
                delay = min(_retry_delay(msg), 10.0)
                if 0 < delay < _remaining():
                    time.sleep(delay)
                    continue
                break
            if "503" in msg or "UNAVAILABLE" in msg:
                last_err = e
                delay = min([2.0, 4.0, 8.0][attempt], 10.0)
                if 0 < delay < _remaining():
                    time.sleep(delay)
                    continue
                break
            if "500" in msg or "INTERNAL" in msg:
                last_err = e
                delay = min([2.0, 4.0, 8.0][attempt], 10.0)
                if 0 < delay < _remaining():
                    time.sleep(delay)
                    continue
                break
            if _is_connection_error(e):
                last_err = e
                delay = min([2.0, 4.0, 8.0][attempt], 10.0)
                if 0 < delay < _remaining():
                    time.sleep(delay)
                    continue
                break
            if "404" in msg or "NOT_FOUND" in msg:
                last_err = e
                break
            raise
    if last_err is not None:
        raise last_err
    raise RuntimeError("No Gemini key/model available")


def _ask_groq(
    prompt: str,
    system_prompt: str,
    temperature: float,
    *,
    model: str | None = None,
    reasoning_effort: str | None = None,
    max_completion_tokens: int | None = None,
) -> str:
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})
    model = model or config.GROQ_MODEL
    request = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "top_p": 1,
        "max_completion_tokens": min(
            max_completion_tokens or config.GROQ_MAX_COMPLETION_TOKENS,
            config.GROQ_MAX_COMPLETION_TOKENS,
        ),
        "stream": True,
        "stop": None,
    }
    if model.lower().startswith("openai/gpt-oss-"):
        request["reasoning_effort"] = reasoning_effort or config.GROQ_REASONING_EFFORT

    last_err = None
    for attempt in range(3):
        try:
            response = _get_groq_client().chat.completions.create(**request)
            content = []
            for chunk in response:
                if not getattr(chunk, "choices", None):
                    continue
                delta = getattr(chunk.choices[0], "delta", None)
                text = getattr(delta, "content", None) if delta else None
                if text:
                    content.append(text)
            result = "".join(content).strip()
            if not result:
                raise RuntimeError("Groq returned an empty response.")
            return result
        except Exception as e:
            last_err = e
            msg = str(e)
            if "429" in msg or "RATE_LIMIT" in msg or "rate limit" in msg.lower():
                delay = min(_retry_delay(msg), 10.0)
                if attempt < 2 and delay <= 10.0:
                    time.sleep(delay)
                    continue
            raise
    raise last_err


def _request_freemodel(prompt: str, system_prompt: str, temperature: float, max_output_tokens=None, *, model=None):
    from . import billing

    user_id, _ = billing.request_context()
    if billing.enabled() and user_id:
        api_key = billing.shared_freemodel_key()
        key_source = "WordPI server configuration"
    else:
        api_key = os.getenv(config.FREEMODEL_API_KEY, "").strip()
        key_source = "local FreeModel settings"
    if not api_key:
        raise RuntimeError(f"No API key is configured in the {key_source} used for this request.")

    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})
    model = model or config.FREEMODEL_MODEL
    body_data = {"model": model, "messages": messages, "temperature": temperature}
    if max_output_tokens is not None:
        body_data["max_tokens"] = max_output_tokens
    if model.lower().startswith(("gemini-3", "google/gemini-3")):
        body_data["reasoning_effort"] = config.FREEMODEL_REASONING_EFFORT
    body = json.dumps(body_data).encode("utf-8")
    request = urllib.request.Request(
        f"{config.FREEMODEL_BASE_URL}/chat/completions",
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=150) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:1000]
        lowered_detail = detail.lower()
        if e.code == 403 and ("upgrade_required" in lowered_detail or "paid model" in lowered_detail):
            raise RuntimeError(
                f"The API key from {key_source} does not have access to {model}. "
                "Gemini 3.8 access must be enabled for this key. Your WordPI PI balance does not change "
                "the access attached to the API key."
            ) from e
        if e.code == 401:
            raise RuntimeError(
                f"The API key from {key_source} was rejected. Check that WordPI is using the intended key."
            ) from e
        if e.code in (502, 503, 504):
            raise FreeModelTransientError(
                f"FreeModel API returned HTTP {e.code}: {detail}"
            ) from e
        raise RuntimeError(f"FreeModel API returned HTTP {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"FreeModel connection failed: {e.reason}") from e

    return payload


def _ask_freemodel(prompt, system_prompt, temperature, *, purpose="other", max_output_tokens=None):
    from . import billing, usage

    input_chars = len(prompt) + len(system_prompt or "")
    if input_chars > config.FREEMODEL_INPUT_CHAR_LIMIT:
        raise RuntimeError(
            "FreeModel request was not sent because its input exceeds the local size limit. "
            "Disable approved examples or select a shorter passage."
        )
    max_output_tokens = min(max_output_tokens or config.FREEMODEL_OUTPUT_LIMIT,
                            config.FREEMODEL_OUTPUT_LIMIT)
    user_id, job_id = billing.request_context()
    model = billing.request_model(config.FREEMODEL_MODEL)
    reservation_id = None
    if billing.enabled():
        if not user_id:
            raise RuntimeError("A WordPI wallet session is required for server-funded generation.")
        if config.LLM_PROVIDER != "freemodel" or not billing.model_supported(model):
            raise RuntimeError(
                "Prepaid wallet generation is available only with a supported FreeModel model."
            )
        reservation_id = billing.reserve_request(
            user_id, job_id, model, input_chars, max_output_tokens
        )
    start = time.monotonic()
    output = ""
    reported = None
    finish_reason = None
    status = "error"
    chargeable_response = False
    wallet_charged_units = None
    try:
        payload = None
        for attempt in range(3):
            try:
                payload = _request_freemodel(
                    prompt, system_prompt, temperature, max_output_tokens, model=model
                )
                break
            except FreeModelTransientError as error:
                if attempt == 2:
                    if billing.enabled():
                        raise RuntimeError(
                            "The rewrite service stayed overloaded after three attempts. "
                            "No PI tokens were charged. Please retry shortly."
                        ) from error
                    raise RuntimeError(
                        "The rewrite service stayed overloaded after three attempts. Please retry shortly."
                    ) from error
                time.sleep(0.75 * (attempt + 1))
        reported = payload.get("usage")
        try:
            choice = payload["choices"][0]
            content = choice["message"]["content"]
        except (KeyError, IndexError, TypeError) as e:
            raise RuntimeError("FreeModel returned an unexpected chat-completion response") from e
        finish_reason = choice.get("finish_reason")
        output = content if isinstance(content, str) else ""
        if str(finish_reason or "").lower() in ("length", "max_tokens"):
            raise RuntimeError(
                "The model hit its response limit before finishing this rewrite. "
                "The previous text was kept and this incomplete response was not charged."
            )
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("FreeModel returned an empty response")
        output = content.strip()
        chargeable_response = True
        status = "ok"
        return output
    finally:
        billable_plan_units = (
            billing.calculate_plan_units(model, reported) if chargeable_response else None
        )
        if billable_plan_units is None and chargeable_response:
            billable_plan_units = billing.estimate_plan_units(
                model, input_chars, len(output)
            )
        if reservation_id:
            wallet_charged_units = billing.settle_request(
                reservation_id, reported if chargeable_response else None,
                response_received=chargeable_response,
                estimated_units=billable_plan_units,
            )
        usage.record(
            model=model, purpose=purpose, elapsed=time.monotonic() - start,
            input_chars=input_chars, output_chars=len(output),
            provider_usage=reported, status=status, finish_reason=finish_reason,
            output_limit=max_output_tokens, system_chars=len(system_prompt or ""), prompt_chars=len(prompt),
            job_id=job_id, billable_plan_units=billable_plan_units,
            wallet_charged_units=wallet_charged_units,
            output_words=len(output.split()) if chargeable_response else 0,
        )


def ask(prompt: str, system_prompt: str = None, temperature: float = 0.4, *,
        purpose="other", max_output_tokens=None) -> str:
    if config.LLM_PROVIDER == "freemodel":
        return _ask_freemodel(prompt, system_prompt, temperature, purpose=purpose,
                              max_output_tokens=max_output_tokens)
    if config.LLM_PROVIDER == "gemini":
        try:
            return _ask_gemini(prompt, system_prompt, temperature)
        except Exception as e:
            if not _is_fallback_error(e):
                raise
            if _groq_available():
                try:
                    return _ask_groq(prompt, system_prompt, temperature, model=config.LLM_MODEL)
                except Exception as groq_err:
                    raise RuntimeError(
                        f"Gemini API unavailable and Groq fallback failed: {groq_err}"
                    ) from e
            raise RuntimeError(
                "Gemini API unavailable and no GROQ_API_KEY is set for automatic fallback."
            ) from e
    return _ask_groq(
        prompt, system_prompt, config.GROQ_TEMPERATURE,
        max_completion_tokens=max_output_tokens,
    )
