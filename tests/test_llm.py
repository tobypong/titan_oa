"""100% offline tests for LLM adapters (Gemini, Groq, Ollama) and provider factory."""

from __future__ import annotations

import json

import httpx
import pytest

from research_agent.config import Config
from research_agent.llm.base import LLMError, strip_json_fences
from research_agent.llm.factory import create_llm_provider, resolve_provider_name
from research_agent.llm.gemini import GeminiProvider
from research_agent.llm.groq import GroqProvider
from research_agent.llm.ollama import OllamaProvider


def test_strip_json_fences() -> None:
    raw = '```json\n{"action": "synthesize"}\n```'
    assert strip_json_fences(raw) == '{"action": "synthesize"}'
    assert strip_json_fences('{"a": 1}') == '{"a": 1}'


# ---------------------------------------------------------------------------
# GeminiProvider
# ---------------------------------------------------------------------------


def test_gemini_uses_header_not_url_param_and_json_mode() -> None:
    captured_requests: list[tuple[str, dict[str, str], dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append((str(request.url), dict(request.headers), body))
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [{"text": '```json\n{"action": "synthesize", "reasoning": "ok"}\n```'}]
                        }
                    }
                ],
                "usageMetadata": {"promptTokenCount": 42, "candidatesTokenCount": 12},
            },
        )

    secret = "gem_test_secret_abc123"
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = GeminiProvider(api_key=secret, client=client)
        resp = provider.generate_json("sys prompt", "user prompt", schema_hint='{"action": "str"}')

    assert resp.parsed_json == {"action": "synthesize", "reasoning": "ok"}
    assert resp.input_tokens == 42
    assert resp.output_tokens == 12
    assert resp.provider == "gemini"
    assert resp.model == "gemini-3-flash-preview"

    url, headers, payload = captured_requests[0]
    assert "?key=" not in url
    assert secret not in url
    assert headers.get("x-goog-api-key") == secret
    assert payload["generationConfig"]["responseMimeType"] == "application/json"
    assert payload["system_instruction"]["parts"][0]["text"] == "sys prompt"


def test_gemini_429_retry_after_and_automatic_fallback_model() -> None:
    calls: list[str] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "gemini-3-flash-preview:" in url:
            return httpx.Response(
                429,
                headers={"Retry-After": "2"},
                json={"error": {"message": "Quota exceeded"}},
            )
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "Fallback synthesis OK"}]}}],
                "usageMetadata": {"promptTokenCount": 15, "candidatesTokenCount": 8},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = GeminiProvider(
            api_key="gem_secret_xyz",
            model_name="gemini-3-flash-preview",
            fallback_model="gemini-3.1-flash-lite",
            client=client,
            sleep_fn=sleeps.append,
            max_retries=1,
            base_delay_s=0.1,
        )
        resp = provider.generate_text("sys", "usr")

    assert resp.text == "Fallback synthesis OK"
    assert resp.model == "gemini-3.1-flash-lite"
    assert len(calls) == 3  # 2 primary attempts (initial + 1 retry) + 1 fallback
    assert sleeps == [2.0]  # Retry-After header respected


def test_gemini_404_immediate_fallback_no_retries() -> None:
    calls: list[str] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "gemini-3-flash-preview:" in url:
            return httpx.Response(
                404,
                json={"error": {"message": "Model not found"}},
            )
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "Fallback 404 OK"}]}}],
                "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 6},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = GeminiProvider(
            api_key="gem_secret_xyz",
            client=client,
            sleep_fn=sleeps.append,
            max_retries=2,
            base_delay_s=0.5,
        )
        resp = provider.generate_text("sys", "usr")

    assert resp.text == "Fallback 404 OK"
    assert resp.model == "gemini-3.1-flash-lite"
    assert len(calls) == 2  # 1 primary 404 (no retries) + 1 fallback
    assert sleeps == []


def test_gemini_redacts_secret_in_llm_error() -> None:
    secret = "gem_super_secret_98765"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            text=f"Invalid credential {secret} at https://example.com?key={secret}",
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = GeminiProvider(api_key=secret, client=client, max_retries=0)
        with pytest.raises(LLMError) as exc_info:
            provider.generate_text("sys", "usr")

    err_msg = str(exc_info.value)
    assert secret not in err_msg
    assert "key=***" in err_msg
    assert exc_info.value.status_code == 403


# ---------------------------------------------------------------------------
# GroqProvider & OllamaProvider
# ---------------------------------------------------------------------------


def test_groq_request_format_json_parsing_and_error_redaction() -> None:
    captured_payloads: list[dict] = []
    secret = "gsk_test_secret_456"

    def ok_handler(request: httpx.Request) -> httpx.Response:
        captured_payloads.append(json.loads(request.content.decode("utf-8")))
        assert request.headers.get("authorization") == f"Bearer {secret}"
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"action": "call_tool"}'}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 5},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(ok_handler)) as client:
        provider = GroqProvider(api_key=secret, client=client)
        resp = provider.generate_json("sys", "usr")

    assert resp.parsed_json == {"action": "call_tool"}
    assert resp.model == "openai/gpt-oss-120b"
    assert resp.input_tokens == 20
    assert resp.output_tokens == 5
    assert captured_payloads[0]["response_format"] == {"type": "json_object"}

    def err_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text=f"Unauthorized Bearer {secret}")

    with httpx.Client(transport=httpx.MockTransport(err_handler)) as client:
        provider = GroqProvider(api_key=secret, client=client, max_retries=0)
        with pytest.raises(LLMError) as exc_info:
            provider.generate_text("sys", "usr")

    assert secret not in str(exc_info.value)


def test_ollama_request_format_json_and_text_and_errors() -> None:
    captured: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        captured.append((str(request.url), payload))
        if payload.get("format") == "json":
            return httpx.Response(
                200,
                json={
                    "message": {"content": '{"action": "synthesize"}'},
                    "prompt_eval_count": 11,
                    "eval_count": 4,
                },
            )
        return httpx.Response(
            200,
            json={
                "message": {"content": "## Answer\nBasel III [1]."},
                "prompt_eval_count": 30,
                "eval_count": 15,
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = OllamaProvider(base_url="http://localhost:11434", model_name="qwen2.5:7b", client=client)
        j_resp = provider.generate_json("sys", "usr")
        t_resp = provider.generate_text("sys", "usr")

    assert j_resp.parsed_json == {"action": "synthesize"}
    assert t_resp.text == "## Answer\nBasel III [1]."
    assert captured[0][0] == "http://localhost:11434/api/chat"
    assert captured[0][1]["stream"] is False
    assert captured[0][1]["format"] == "json"
    assert "format" not in captured[1][1]

    def empty_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"content": ""}})

    with httpx.Client(transport=httpx.MockTransport(empty_handler)) as client:
        provider = OllamaProvider(client=client)
        with pytest.raises(LLMError) as exc_info:
            provider.generate_text("sys", "usr")
    assert exc_info.value.error_type == "empty_response"


# ---------------------------------------------------------------------------
# Factory precedence & missing key handling
# ---------------------------------------------------------------------------


def test_factory_auto_precedence_and_missing_key_error() -> None:
    cfg_all = Config(llm_provider="auto", gemini_api_key="g_key", groq_api_key="q_key")
    assert resolve_provider_name(cfg_all) == "gemini"
    assert isinstance(create_llm_provider(cfg_all), GeminiProvider)

    cfg_groq = Config(llm_provider="auto", gemini_api_key=None, groq_api_key="q_key")
    assert resolve_provider_name(cfg_groq) == "groq"
    assert isinstance(create_llm_provider(cfg_groq), GroqProvider)

    cfg_ollama = Config(llm_provider="auto", gemini_api_key=None, groq_api_key=None)
    assert resolve_provider_name(cfg_ollama) == "ollama"
    assert isinstance(create_llm_provider(cfg_ollama), OllamaProvider)

    with pytest.raises(LLMError) as exc_info:
        create_llm_provider(Config(llm_provider="gemini", gemini_api_key=None))
    assert exc_info.value.error_type == "auth_error"

    with pytest.raises(LLMError) as exc_info2:
        create_llm_provider(Config(llm_provider="groq", groq_api_key=None))
    assert exc_info2.value.error_type == "auth_error"
