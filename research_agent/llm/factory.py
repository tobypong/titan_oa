"""Factory for constructing configured LLMProvider instances."""

from __future__ import annotations

import httpx

from research_agent.config import Config
from research_agent.llm.base import LLMError, LLMProvider
from research_agent.llm.gemini import GeminiProvider
from research_agent.llm.groq import GroqProvider
from research_agent.llm.ollama import OllamaProvider


def resolve_provider_name(config: Config) -> str:
    """Resolve 'auto' to a concrete provider name based on available keys."""
    selected = (config.llm_provider or "auto").strip().lower()
    if selected == "auto":
        if config.gemini_api_key:
            return "gemini"
        if config.groq_api_key:
            return "groq"
        return "ollama"
    return selected


def create_llm_provider(
    config: Config,
    client: httpx.Client | None = None,
) -> LLMProvider:
    """Instantiate the configured LLMProvider, failing cleanly on missing keys."""
    provider = resolve_provider_name(config)

    if provider == "gemini":
        if not config.gemini_api_key:
            raise LLMError(
                "LLM provider 'gemini' selected, but GEMINI_API_KEY is not configured.",
                provider="gemini",
                model=config.gemini_model,
                error_type="auth_error",
                retryable=False,
            )
        return GeminiProvider(
            api_key=config.gemini_api_key,
            model_name=config.gemini_model,
            fallback_model=config.gemini_fallback_model,
            client=client,
            timeout_s=config.http_timeout_s,
        )

    if provider == "groq":
        if not config.groq_api_key:
            raise LLMError(
                "LLM provider 'groq' selected, but GROQ_API_KEY is not configured.",
                provider="groq",
                model=config.groq_model,
                error_type="auth_error",
                retryable=False,
            )
        return GroqProvider(
            api_key=config.groq_api_key,
            model_name=config.groq_model,
            client=client,
            timeout_s=config.http_timeout_s,
        )

    if provider == "ollama":
        return OllamaProvider(
            base_url=config.ollama_base_url,
            model_name=config.ollama_model,
            client=client,
            timeout_s=config.http_timeout_s,
        )

    raise LLMError(
        f"Unsupported LLM provider '{provider}'. Expected one of: auto, gemini, groq, ollama.",
        provider=provider,
        error_type="config_error",
        retryable=False,
    )
