"""Ollama local chat LLM provider (pure httpx)."""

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


class OllamaProvider(LLMProvider):
    """Ollama /api/chat client with stream=false and JSON format support."""

    provider_name = "ollama"

    def __init__(
        self,
        base_url: str = "http://localhost:11434",
        model_name: str = "qwen2.5:7b",
        *,
        client: httpx.Client | None = None,
        timeout_s: float = 20.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        max_retries: int = 2,
        base_delay_s: float = 0.5,
        max_delay_s: float = 8.0,
    ) -> None:
        super().__init__(
            client=client,
            timeout_s=timeout_s,
            sleep_fn=sleep_fn,
            max_retries=max_retries,
            base_delay_s=base_delay_s,
            max_delay_s=max_delay_s,
        )
        self.base_url = (base_url or "http://localhost:11434").strip().rstrip("/")
        self.model_name = (model_name or "qwen2.5:7b").strip()

    def _endpoint(self) -> str:
        return f"{self.base_url}/api/chat"

    def _invoke(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float,
        json_mode: bool,
    ) -> tuple[str, int, int, float]:
        headers = {"Content-Type": "application/json"}
        messages: list[dict[str, str]] = []
        if system_prompt and system_prompt.strip():
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_prompt})

        payload: dict[str, Any] = {
            "model": self.model_name,
            "messages": messages,
            "stream": False,
            "options": {"temperature": temperature},
        }
        if json_mode:
            payload["format"] = "json"

        data, latency_ms = self._post_json_with_retry(
            self._endpoint(),
            headers=headers,
            payload=payload,
            model=self.model_name,
        )

        message = data.get("message") if isinstance(data.get("message"), dict) else {}
        content = str(message.get("content") or "").strip()
        if not content:
            raise LLMError(
                "Ollama returned empty message content",
                provider=self.provider_name,
                model=self.model_name,
                error_type="empty_response",
                retryable=False,
            )

        input_tokens = int(data.get("prompt_eval_count") or 0)
        output_tokens = int(data.get("eval_count") or 0)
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
