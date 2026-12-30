"""Base LLM provider abstractions, response models, retry logic, and JSON helpers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
import json
import random
import re
import time
from typing import Any, Callable, Iterable

import httpx

from research_agent.config import sanitize_secrets

_FENCE_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)


class LLMError(RuntimeError):
    """Sanitized error raised on LLM transport, HTTP, quota, or parse failures."""

    def __init__(
        self,
        message: str,
        *,
        provider: str = "",
        model: str = "",
        status_code: int | None = None,
        error_type: str = "llm_error",
        retryable: bool = False,
        secrets: Iterable[str | None] = (),
    ) -> None:
        cleaned = sanitize_secrets(message, secrets)
        super().__init__(cleaned)
        self.provider = provider
        self.model = model
        self.status_code = status_code
        self.error_type = error_type
        self.retryable = retryable


@dataclass
class LLMResponse:
    """Standardized response returned by all LLM provider implementations."""

    text: str
    parsed_json: dict[str, Any] | list[Any] | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    model: str = ""
    provider: str = ""
    latency_ms: float = 0.0


def strip_json_fences(raw_text: str) -> str:
    """Strip optional markdown code fences surrounding JSON output."""
    text = (raw_text or "").strip()
    match = _FENCE_RE.match(text)
    if match:
        return match.group(1).strip()
    return text


def parse_json_response(
    raw_text: str,
    *,
    provider: str = "",
    model: str = "",
    secrets: Iterable[str | None] = (),
) -> dict[str, Any] | list[Any]:
    """Parse JSON object or array from model output, stripping markdown fences."""
    cleaned = strip_json_fences(raw_text)
    if not cleaned:
        raise LLMError(
            "Model returned empty response instead of JSON",
            provider=provider,
            model=model,
            error_type="parse_error",
            retryable=False,
            secrets=secrets,
        )
    try:
        parsed = json.loads(cleaned)
    except (json.JSONDecodeError, ValueError) as exc:
        raise LLMError(
            f"Failed to parse JSON response: {exc}",
            provider=provider,
            model=model,
            error_type="parse_error",
            retryable=False,
            secrets=secrets,
        ) from exc

    if not isinstance(parsed, (dict, list)):
        raise LLMError(
            f"Expected JSON object or array, got {type(parsed).__name__}",
            provider=provider,
            model=model,
            error_type="parse_error",
            retryable=False,
            secrets=secrets,
        )
    return parsed


def parse_retry_after(headers: httpx.Headers) -> float | None:
    """Parse numeric Retry-After header seconds if present."""
    raw = headers.get("Retry-After")
    if not raw:
        return None
    try:
        val = float(raw.strip())
        return val if val >= 0 else None
    except ValueError:
        return None


def compute_backoff_delay(
    attempt: int,
    *,
    base_delay_s: float = 0.5,
    max_delay_s: float = 8.0,
    jitter: float = 0.25,
    retry_after_s: float | None = None,
    rng: random.Random | None = None,
) -> float:
    """Compute Retry-After-aware exponential backoff delay with jitter."""
    exp_delay = min(max_delay_s, base_delay_s * (2 ** max(0, attempt)))
    rand_impl = rng if rng is not None else random
    jitter_mult = 1.0 + rand_impl.uniform(-jitter, jitter)
    delay = max(0.0, exp_delay * jitter_mult)
    if retry_after_s is not None and retry_after_s > 0:
        cap = max(max_delay_s, 30.0)
        respected = min(float(retry_after_s), cap)
        if respected > delay:
            delay = respected
    return round(delay, 6)


class LLMProvider(ABC):
    """Abstract interface for LLM providers (Gemini, Groq, Ollama)."""

    provider_name: str = ""
    model_name: str = ""

    def __init__(
        self,
        *,
        client: httpx.Client | None = None,
        timeout_s: float = 20.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        max_retries: int = 2,
        base_delay_s: float = 0.5,
        max_delay_s: float = 8.0,
    ) -> None:
        self.client = client
        self.timeout_s = float(timeout_s)
        self.sleep_fn = sleep_fn
        self.max_retries = max(0, int(max_retries))
        self.base_delay_s = float(base_delay_s)
        self.max_delay_s = float(max_delay_s)

    @abstractmethod
    def generate_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema_hint: str | None = None,
        temperature: float = 0.0,
    ) -> LLMResponse:
        """Generate and parse a structured JSON response."""

    @abstractmethod
    def generate_text(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.1,
    ) -> LLMResponse:
        """Generate a free-form text/Markdown response."""

    def _post_json_with_retry(
        self,
        url: str,
        *,
        headers: dict[str, str],
        payload: dict[str, Any],
        model: str,
        secrets: Iterable[str | None] = (),
    ) -> tuple[dict[str, Any], float]:
        """Execute HTTP POST JSON with retry/backoff on 429, 5xx, timeouts, and network errors."""
        start = time.perf_counter()
        owns_client = self.client is None
        client = self.client or httpx.Client(timeout=self.timeout_s, follow_redirects=True)
        secret_tuple = tuple(s for s in secrets if s)

        try:
            last_error: LLMError | None = None
            for attempt in range(self.max_retries + 1):
                retry_after_s: float | None = None
                try:
                    resp = client.post(
                        url,
                        headers=headers,
                        json=payload,
                        timeout=self.timeout_s,
                    )
                except httpx.TimeoutException as exc:
                    last_error = LLMError(
                        f"{self.provider_name} request timed out: {exc}",
                        provider=self.provider_name,
                        model=model,
                        error_type="timeout",
                        retryable=True,
                        secrets=secret_tuple,
                    )
                except httpx.HTTPError as exc:
                    last_error = LLMError(
                        f"{self.provider_name} network error: {exc}",
                        provider=self.provider_name,
                        model=model,
                        error_type="network_error",
                        retryable=True,
                        secrets=secret_tuple,
                    )
                else:
                    if resp.status_code == 200:
                        try:
                            data = resp.json()
                        except (json.JSONDecodeError, ValueError) as exc:
                            raise LLMError(
                                f"{self.provider_name} returned invalid JSON body: {exc}",
                                provider=self.provider_name,
                                model=model,
                                status_code=resp.status_code,
                                error_type="parse_error",
                                retryable=False,
                                secrets=secret_tuple,
                            ) from exc
                        if not isinstance(data, dict):
                            raise LLMError(
                                f"{self.provider_name} JSON response was not an object",
                                provider=self.provider_name,
                                model=model,
                                status_code=resp.status_code,
                                error_type="parse_error",
                                retryable=False,
                                secrets=secret_tuple,
                            )
                        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
                        return data, latency_ms

                    retry_after_s = parse_retry_after(resp.headers)
                    body_preview = sanitize_secrets((resp.text or "")[:300], secret_tuple)
                    if resp.status_code == 429:
                        last_error = LLMError(
                            f"{self.provider_name} HTTP 429 rate limit/quota exceeded: {body_preview}",
                            provider=self.provider_name,
                            model=model,
                            status_code=429,
                            error_type="http_429",
                            retryable=True,
                            secrets=secret_tuple,
                        )
                    elif 500 <= resp.status_code < 600:
                        last_error = LLMError(
                            f"{self.provider_name} HTTP {resp.status_code} server error: {body_preview}",
                            provider=self.provider_name,
                            model=model,
                            status_code=resp.status_code,
                            error_type="http_5xx",
                            retryable=True,
                            secrets=secret_tuple,
                        )
                    else:
                        raise LLMError(
                            f"{self.provider_name} HTTP {resp.status_code}: {body_preview}",
                            provider=self.provider_name,
                            model=model,
                            status_code=resp.status_code,
                            error_type="http_4xx",
                            retryable=False,
                            secrets=secret_tuple,
                        )

                if attempt < self.max_retries and last_error is not None and last_error.retryable:
                    delay = compute_backoff_delay(
                        attempt,
                        base_delay_s=self.base_delay_s,
                        max_delay_s=self.max_delay_s,
                        retry_after_s=retry_after_s,
                    )
                    if delay > 0:
                        self.sleep_fn(delay)
                    continue
                break

            assert last_error is not None
            raise last_error
        finally:
            if owns_client:
                client.close()
