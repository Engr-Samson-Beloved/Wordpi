"""Private settings for the local GhostWriter instance."""
import json
import os
from pathlib import Path
import tempfile
import threading

from . import config

_PATH = Path(__file__).resolve().parent.parent / "data" / "local_settings.json"
_LOCK = threading.Lock()
_KEY_NAMES = {
    "gemini_api_key": config.GEMINI_API_KEY,
    "freemodel_api_key": config.FREEMODEL_API_KEY,
    "groq_api_key": config.GROQ_API_KEY,
}
_ENVIRONMENT_KEYS = {
    env_name: os.getenv(env_name, "")
    for env_name in (*_KEY_NAMES.values(), config.GEMINI_API_SECRET)
}


def _read():
    try:
        value = json.loads(_PATH.read_text(encoding="utf8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _apply(values):
    for field, env_name in _KEY_NAMES.items():
        if field in values:
            local_key = str(values[field] or "").strip()
            environment_key = _ENVIRONMENT_KEYS.get(env_name, "").strip()
            if local_key:
                os.environ[env_name] = local_key
                if field == "gemini_api_key":
                    os.environ[config.GEMINI_API_SECRET] = ""
            elif environment_key:
                os.environ[env_name] = environment_key
            else:
                os.environ.pop(env_name, None)
            if field == "gemini_api_key" and not local_key:
                environment_secret = _ENVIRONMENT_KEYS.get(config.GEMINI_API_SECRET, "").strip()
                if environment_secret:
                    os.environ[config.GEMINI_API_SECRET] = environment_secret
                else:
                    os.environ.pop(config.GEMINI_API_SECRET, None)
    for field, config_name, env_name in (
        ("provider", "LLM_PROVIDER", "GHOSTWRITER_PROVIDER"),
        ("gemini_model", "GEMINI_MODEL", "GEMINI_MODEL"),
        ("freemodel_model", "FREEMODEL_MODEL", "FREEMODEL_MODEL"),
        ("freemodel_reasoning_effort", "FREEMODEL_REASONING_EFFORT", "FREEMODEL_REASONING_EFFORT"),
        ("groq_model", "GROQ_MODEL", "GROQ_MODEL"),
        ("groq_reasoning_effort", "GROQ_REASONING_EFFORT", "GROQ_REASONING_EFFORT"),
    ):
        if values.get(field):
            value = str(values[field])
            setattr(config, config_name, value)
            os.environ[env_name] = value


def apply():
    """Apply saved local settings without returning secret values."""
    with _LOCK:
        _apply(_read())


def save(settings):
    """Atomically save settings with owner-only file permissions."""
    with _LOCK:
        values = _read()
        for field in _KEY_NAMES:
            if field in settings:
                values[field] = settings[field]
        for field in (
            "provider", "gemini_model", "freemodel_model", "freemodel_reasoning_effort",
            "groq_model", "groq_reasoning_effort",
        ):
            if settings.get(field):
                values[field] = settings[field]
        _PATH.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf8", dir=_PATH.parent, prefix=".local-settings-",
                delete=False,
            ) as handle:
                temporary_path = Path(handle.name)
                os.chmod(temporary_path, 0o600)
                json.dump(values, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, _PATH)
        finally:
            if temporary_path and temporary_path.exists():
                temporary_path.unlink()
        _apply(values)


def public_status():
    values = _read()
    gemini_local = bool(str(values.get("gemini_api_key", "")).strip())
    freemodel_local = bool(str(values.get("freemodel_api_key", "")).strip())
    groq_local = bool(str(values.get("groq_api_key", "")).strip())
    gemini_environment = bool(
        os.getenv(config.GEMINI_API_KEY, "").strip() or os.getenv(config.GEMINI_API_SECRET, "").strip()
    )
    freemodel_environment = bool(os.getenv(config.FREEMODEL_API_KEY, "").strip())
    groq_environment = bool(os.getenv(config.GROQ_API_KEY, "").strip())
    return {
        "provider": config.LLM_PROVIDER,
        "gemini_configured": gemini_local or gemini_environment,
        "freemodel_configured": freemodel_local or freemodel_environment,
        "groq_configured": groq_local or groq_environment,
        "gemini_key_source": "saved locally" if gemini_local else "environment" if gemini_environment else "not configured",
        "freemodel_key_source": "saved locally" if freemodel_local else "environment" if freemodel_environment else "not configured",
        "groq_key_source": "saved locally" if groq_local else "environment" if groq_environment else "not configured",
        "gemini_model": config.GEMINI_MODEL,
        "freemodel_model": config.FREEMODEL_MODEL,
        "freemodel_reasoning_effort": config.FREEMODEL_REASONING_EFFORT,
        "groq_model": config.GROQ_MODEL,
        "groq_reasoning_effort": config.GROQ_REASONING_EFFORT,
    }


def key_source(provider):
    status = public_status()
    if provider == "gemini":
        return status["gemini_key_source"]
    if provider == "freemodel":
        return status["freemodel_key_source"]
    if provider == "groq":
        return status["groq_key_source"]
    return "not configured"
