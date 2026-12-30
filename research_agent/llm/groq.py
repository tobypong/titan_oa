"""Groq OpenAI-compatible Chat Completions LLM provider (pure httpx)."""

from __future__ import annotations

import time
from typing import Any, Callable

import httpx

from research_agent.llm.base import (
    LLMError,
    LLMProvider,
    LLMResponse,
    parse_json_response,
)

GROQ_CHAT_COMPLETIONS_URL = "https://api.groq.com/openai/v1/chat/completions"


class GroqProvider(LLMProvider):
    """Groq OpenAI-compatible chat completions client."""

    provider_name = "groq"

    def __init__(
        self,
        api_key: str,
        model_name: str = "llama-3.3-70b-versatile",
        *,
        client: httpx.Client | None = None,
        timeout_s: float = 20.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        max_retries: int = 2,
        base_delay_s: float = 0.5,
        max_delay_s: float = 8.0,
    ) -> None:
        cleaned_key = (api_key or "").strip()
        if not cleaned_key:
            raise LLMError(
                "GROQ_API_KEY is required for GroqProvider.",
                provider=self.provider_name,
                model=model_name,
                error_type="auth_error",
                retryable=False,
            )
        super().__init__(
            client=client,
            timeout_s=timeout_s,
            sleep_fn=sleep_fn,
            max_retries=max_retries,
            base_delay_s=base_delay_s,
            max_delay_s=max_delay_s,
        )
        self.api_key = cleaned_key
        self.model_name = (model_name or "llama-3.3-70b-versatile").strip()

    def _invoke(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float,
        json_mode: bool,
    ) -> tuple[str, int, int, float]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        messages: list[dict[str, str]] = []
        if system_prompt and system_prompt.strip():
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_prompt})

        payload: dict[str, Any] = {
            "model": self.model_name,
            "messages": messages,
            "temperature": temperature,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        data, latency_ms = self._post_json_with_retry(
            GROQ_CHAT_COMPLETIONS_URL,
            headers=headers,
            payload=payload,
            model=self.model_name,
            secrets=(self.api_key,),
        )

        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMError(
                "Groq returned no choices",
                provider=self.provider_name,
                model=self.model_name,
                error_type="empty_response",
                retryable=False,
                secrets=(self.api_key,),
            )

        first = choices[0] if isinstance(choices[0], dict) else {}
        message = first.get("message") if isinstance(first.get("message"), dict) else {}
        content = str(message.get("content") or "").strip()
        if not content:
            raise LLMError(
                "Groq returned empty message content",
                provider=self.provider_name,
                model=self.model_name,
                error_type="empty_response",
                retryable=False,
                secrets=(self.api_key,),
            )

        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        input_tokens = int(usage.get("prompt_tokens") or 0)
        output_tokens = int(usage.get("completion_tokens") or 0)
        return content, input_tokens, output_tokens, latency_ms

    def generate_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema_hint: str | None = None,
        temperature: float = 0.0,
    ) -> LLMResponse:
        effective_user = user_prompt
        if schema_hint:
            effective_user = f"{user_prompt}\n\nExpected JSON schema:\n{schema_hint}"

        text, in_tok, out_tok, latency_ms = self._invoke(
            system_prompt,
            effective_user,
            temperature=temperature,
            json_mode=True,
        )
        parsed = parse_json_response(
            text,
            provider=self.provider_name,
            model=self.model_name,
            secrets=(self.api_key,),
        )
        return LLMResponse(
            text=text,
            parsed_json=parsed,
            input_tokens=in_tok,
            output_tokens=out_tok,
            model=self.model_name,
            provider=self.provider_name,
            latency_ms=latency_ms,
        )

    def generate_text(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.1,
    ) -> LLMResponse:
        text, in_tok, out_tok, latency_ms = self._invoke(
            system_prompt,
            user_prompt,
            temperature=temperature,
            json_mode=False,
        )
        return LLMResponse(
            text=text,
            parsed_json=None,
            input_tokens=in_tok,
            output_tokens=out_tok,
            model=self.model_name,
            provider=self.provider_name,
            latency_ms=latency_ms,
        )
