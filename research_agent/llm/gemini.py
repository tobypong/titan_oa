"""Google Gemini REST API LLM provider (pure httpx, x-goog-api-key header)."""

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

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"


class GeminiProvider(LLMProvider):
    """Gemini generateContent client with x-goog-api-key auth and 429 fallback."""

    provider_name = "gemini"

    def __init__(
        self,
        api_key: str,
        model_name: str = "gemini-3-flash-preview",
        fallback_model: str | None = "gemini-3.1-flash-lite",
        *,
        client: httpx.Client | None = None,
        timeout_s: float = 30.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        max_retries: int = 2,
        base_delay_s: float = 0.5,
        max_delay_s: float = 8.0,
    ) -> None:
        cleaned_key = (api_key or "").strip()
        if not cleaned_key:
            raise LLMError(
                "GEMINI_API_KEY is required for GeminiProvider.",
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
        self.model_name = (model_name or "gemini-3-flash-preview").strip()
        fb = (fallback_model or "").strip()
        self.fallback_model = fb if fb else None

    def _endpoint(self, model: str) -> str:
        return f"{GEMINI_API_BASE}/{model}:generateContent"

    def _build_payload(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float,
        json_mode: bool,
    ) -> dict[str, Any]:
        gen_config: dict[str, Any] = {"temperature": temperature}
        if json_mode:
            gen_config["responseMimeType"] = "application/json"
        payload: dict[str, Any] = {
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": user_prompt}],
                }
            ],
            "generationConfig": gen_config,
        }
        if system_prompt and system_prompt.strip():
            payload["system_instruction"] = {
                "parts": [{"text": system_prompt}],
            }
        return payload

    def _extract_text_and_usage(
        self,
        data: dict[str, Any],
        model: str,
    ) -> tuple[str, int, int]:
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            prompt_fb = data.get("promptFeedback")
            raise LLMError(
                f"Gemini returned no candidates (promptFeedback={prompt_fb!r})",
                provider=self.provider_name,
                model=model,
                error_type="empty_response",
                retryable=False,
                secrets=(self.api_key,),
            )

        first = candidates[0] if isinstance(candidates[0], dict) else {}
        content = first.get("content") if isinstance(first.get("content"), dict) else {}
        parts = content.get("parts") if isinstance(content.get("parts"), list) else []

        text_parts = [
            str(p.get("text", ""))
            for p in parts
            if isinstance(p, dict) and isinstance(p.get("text"), str) and not p.get("thought")
        ]
        if not text_parts:
            text_parts = [
                str(p.get("text", ""))
                for p in parts
                if isinstance(p, dict) and isinstance(p.get("text"), str)
            ]
        text = "".join(text_parts).strip()
        if not text:
            finish_reason = first.get("finishReason")
            raise LLMError(
                f"Gemini returned empty text content (finishReason={finish_reason!r})",
                provider=self.provider_name,
                model=model,
                error_type="empty_response",
                retryable=False,
                secrets=(self.api_key,),
            )

        usage = data.get("usageMetadata") if isinstance(data.get("usageMetadata"), dict) else {}
        input_tokens = int(usage.get("promptTokenCount") or 0)
        output_tokens = int(usage.get("candidatesTokenCount") or 0)
        return text, input_tokens, output_tokens

    def _should_fallback(self, exc: LLMError) -> bool:
        if exc.status_code in {404, 429} or exc.error_type == "http_429":
            return True
        msg_lower = str(exc).lower()
        return "quota" in msg_lower or "resource_exhausted" in msg_lower

    def _invoke(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float,
        json_mode: bool,
    ) -> tuple[str, int, int, str, float]:
        headers = {
            "x-goog-api-key": self.api_key,
            "Content-Type": "application/json",
        }
        payload = self._build_payload(
            system_prompt,
            user_prompt,
            temperature=temperature,
            json_mode=json_mode,
        )

        try:
            data, latency_ms = self._post_json_with_retry(
                self._endpoint(self.model_name),
                headers=headers,
                payload=payload,
                model=self.model_name,
                secrets=(self.api_key,),
            )
            text, in_tok, out_tok = self._extract_text_and_usage(data, self.model_name)
            return text, in_tok, out_tok, self.model_name, latency_ms
        except LLMError as primary_exc:
            if (
                self.fallback_model
                and self.fallback_model != self.model_name
                and self._should_fallback(primary_exc)
            ):
                fb_data, fb_latency = self._post_json_with_retry(
                    self._endpoint(self.fallback_model),
                    headers=headers,
                    payload=payload,
                    model=self.fallback_model,
                    secrets=(self.api_key,),
                )
                text, in_tok, out_tok = self._extract_text_and_usage(fb_data, self.fallback_model)
                return text, in_tok, out_tok, self.fallback_model, fb_latency
            raise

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

        text, in_tok, out_tok, used_model, latency_ms = self._invoke(
            system_prompt,
            effective_user,
            temperature=temperature,
            json_mode=True,
        )
        parsed = parse_json_response(
            text,
            provider=self.provider_name,
            model=used_model,
            secrets=(self.api_key,),
        )
        return LLMResponse(
            text=text,
            parsed_json=parsed,
            input_tokens=in_tok,
            output_tokens=out_tok,
            model=used_model,
            provider=self.provider_name,
            latency_ms=latency_ms,
        )

    def generate_text(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.1,
    ) -> LLMResponse:
        text, in_tok, out_tok, used_model, latency_ms = self._invoke(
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
            model=used_model,
            provider=self.provider_name,
            latency_ms=latency_ms,
        )
