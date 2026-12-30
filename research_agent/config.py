"""Configuration loading and secret-safe sanitization utilities."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
from typing import Any, Iterable

from dotenv import load_dotenv

VALID_LLM_PROVIDERS = frozenset({"auto", "gemini", "groq", "ollama"})

_PLACEHOLDER_VALUES = frozenset(
    {
        "",
        "your_gemini_api_key_here",
        "your_groq_api_key_here",
        "your_fred_api_key_here",
    }
)

_SECRET_QUERY_RE = re.compile(r"(?i)(api_key|key)=([^&\s\"']+)")
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)([A-Za-z0-9._\-~+/=]+)")


def _clean_env_str(name: str, default: str | None = None, *, is_secret: bool = False) -> str | None:
    raw = os.getenv(name)
    if raw is None:
        return default
    val = raw.strip()
    if not val:
        return default if not is_secret else None
    if is_secret and val in _PLACEHOLDER_VALUES:
        return None
    if val in _PLACEHOLDER_VALUES:
        return default
    return val


def sanitize_secrets(text: str, secrets: Iterable[str | None] = ()) -> str:
    """Redact API keys from error messages, URLs, and log strings."""
    if not text:
        return text
    cleaned = _SECRET_QUERY_RE.sub(r"\1=***", text)
    cleaned = _BEARER_RE.sub(r"\1***", cleaned)
    for secret in secrets:
        if secret and len(secret) >= 4:
            cleaned = cleaned.replace(secret, "***")
    return cleaned


def sanitize_data(obj: Any, secrets: Iterable[str | None] = ()) -> Any:
    """Recursively redact secrets across nested dicts, lists, and strings."""
    secret_list = tuple(s for s in secrets if s)
    if isinstance(obj, str):
        return sanitize_secrets(obj, secret_list)
    if isinstance(obj, dict):
        sanitized: dict[Any, Any] = {}
        for k, v in obj.items():
            key_str = sanitize_secrets(str(k), secret_list) if isinstance(k, str) else k
            if isinstance(k, str) and k.lower() in {"api_key", "x-goog-api-key", "authorization"} and v:
                sanitized[key_str] = "***"
            else:
                sanitized[key_str] = sanitize_data(v, secret_list)
        return sanitized
    if isinstance(obj, list):
        return [sanitize_data(item, secret_list) for item in obj]
    if isinstance(obj, tuple):
        return [sanitize_data(item, secret_list) for item in obj]
    return obj


@dataclass
class Config:
    llm_provider: str = "auto"
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-3-flash-preview"
    gemini_fallback_model: str = "gemini-3.1-flash-lite"
    groq_api_key: str | None = None
    groq_model: str = "openai/gpt-oss-120b"
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:7b"
    fred_api_key: str | None = None
    traces_dir: str = "traces"
    http_timeout_s: float = 30.0
    max_steps: int = 10
    confidence_threshold: float = 0.80

    def __post_init__(self) -> None:
        self.llm_provider = (self.llm_provider or "auto").strip().lower()
        if self.llm_provider not in VALID_LLM_PROVIDERS:
            raise ValueError(
                f"Invalid llm_provider '{self.llm_provider}'. Must be one of: {sorted(VALID_LLM_PROVIDERS)}"
            )
        if self.http_timeout_s <= 0:
            raise ValueError(f"http_timeout_s must be > 0, got {self.http_timeout_s}")
        if self.max_steps < 1:
            raise ValueError(f"max_steps must be >= 1, got {self.max_steps}")
        if not (0.0 <= float(self.confidence_threshold) <= 1.0):
            raise ValueError(
                f"confidence_threshold must be between 0.0 and 1.0, got {self.confidence_threshold}"
            )

    def safe_summary(self) -> dict[str, Any]:
        """Return a non-secret configuration summary with boolean key flags."""
        return {
            "llm_provider": self.llm_provider,
            "has_gemini_key": bool(self.gemini_api_key),
            "gemini_model": self.gemini_model,
            "gemini_fallback_model": self.gemini_fallback_model,
            "has_groq_key": bool(self.groq_api_key),
            "groq_model": self.groq_model,
            "ollama_base_url": self.ollama_base_url,
            "ollama_model": self.ollama_model,
            "has_fred_key": bool(self.fred_api_key),
            "traces_dir": self.traces_dir,
            "http_timeout_s": self.http_timeout_s,
            "max_steps": self.max_steps,
            "confidence_threshold": self.confidence_threshold,
        }

    def __repr__(self) -> str:
        def _mask(val: str | None) -> str:
            return "'***'" if val else "None"

        return (
            "Config("
            f"llm_provider={self.llm_provider!r}, "
            f"gemini_api_key={_mask(self.gemini_api_key)}, "
            f"gemini_model={self.gemini_model!r}, "
            f"gemini_fallback_model={self.gemini_fallback_model!r}, "
            f"groq_api_key={_mask(self.groq_api_key)}, "
            f"groq_model={self.groq_model!r}, "
            f"ollama_base_url={self.ollama_base_url!r}, "
            f"ollama_model={self.ollama_model!r}, "
            f"fred_api_key={_mask(self.fred_api_key)}, "
            f"traces_dir={self.traces_dir!r}, "
            f"http_timeout_s={self.http_timeout_s!r}, "
            f"max_steps={self.max_steps!r}, "
            f"confidence_threshold={self.confidence_threshold!r}"
            ")"
        )


def load_config(env_path: str | Path | None = None) -> Config:
    """Load configuration from optional .env file and environment variables."""
    if env_path is not None:
        load_dotenv(dotenv_path=env_path, override=False)
    else:
        load_dotenv(override=False)

    llm_provider = (_clean_env_str("LLM_PROVIDER", "auto") or "auto").lower()
    gemini_api_key = _clean_env_str("GEMINI_API_KEY", None, is_secret=True)
    gemini_model = _clean_env_str("GEMINI_MODEL", "gemini-3-flash-preview") or "gemini-3-flash-preview"
    gemini_fallback_model = (
        _clean_env_str("GEMINI_FALLBACK_MODEL", "gemini-3.1-flash-lite") or "gemini-3.1-flash-lite"
    )
    groq_api_key = _clean_env_str("GROQ_API_KEY", None, is_secret=True)
    groq_model = _clean_env_str("GROQ_MODEL", "openai/gpt-oss-120b") or "openai/gpt-oss-120b"
    ollama_base_url = _clean_env_str("OLLAMA_BASE_URL", "http://localhost:11434") or "http://localhost:11434"
    ollama_model = _clean_env_str("OLLAMA_MODEL", "qwen2.5:7b") or "qwen2.5:7b"
    fred_api_key = _clean_env_str("FRED_API_KEY", None, is_secret=True)
    traces_dir = _clean_env_str("TRACES_DIR", "traces") or "traces"

    timeout_raw = _clean_env_str("HTTP_TIMEOUT_S", "30.0") or "30.0"
    try:
        http_timeout_s = float(timeout_raw)
    except ValueError as exc:
        raise ValueError(f"Invalid HTTP_TIMEOUT_S value: {timeout_raw!r}") from exc

    max_steps_raw = _clean_env_str("MAX_STEPS", "10") or "10"
    try:
        max_steps = int(max_steps_raw)
    except ValueError as exc:
        raise ValueError(f"Invalid MAX_STEPS value: {max_steps_raw!r}") from exc

    conf_raw = _clean_env_str("CONFIDENCE_THRESHOLD", "0.80") or "0.80"
    try:
        confidence_threshold = float(conf_raw)
    except ValueError as exc:
        raise ValueError(f"Invalid CONFIDENCE_THRESHOLD value: {conf_raw!r}") from exc

    return Config(
        llm_provider=llm_provider,
        gemini_api_key=gemini_api_key,
        gemini_model=gemini_model,
        gemini_fallback_model=gemini_fallback_model,
        groq_api_key=groq_api_key,
        groq_model=groq_model,
        ollama_base_url=ollama_base_url.rstrip("/"),
        ollama_model=ollama_model,
        fred_api_key=fred_api_key,
        traces_dir=traces_dir,
        http_timeout_s=http_timeout_s,
        max_steps=max_steps,
        confidence_threshold=confidence_threshold,
    )
