"""Reliability primitives: retries, circuit breakers, fault injection, and fallbacks."""

from __future__ import annotations

from dataclasses import dataclass, field
import random
import re
import time
from typing import Any, Callable

from research_agent.models import ToolResult
from research_agent.tools.registry import ToolRegistry

RETRYABLE_ERROR_TYPES = frozenset({"http_429", "http_5xx", "timeout", "network_error"})
FAULT_MODES = frozenset(
    {"http_503", "http_429", "timeout", "network_error", "parse_error", "empty_result"}
)

DEFAULT_FALLBACK_MAP: dict[str, list[str]] = {
    "arxiv": ["openalex", "wikipedia"],
    "openalex": ["wikipedia"],
    "fred": ["wikipedia"],
}

_FIELD_PREFIX_RE = re.compile(r"(?<![A-Za-z0-9_])(?:all|ti|au|abs|cat|co|jr|rn|id):")
_CAT_CLAUSE_RE = re.compile(r"(?<![A-Za-z0-9_])cat:(?:\"[^\"]*\"|\S+)")
_BOOLEAN_OP_RE = re.compile(r"\b(?:ANDNOT|AND|OR)\b")


def _clean_academic_query(raw_query: str) -> str:
    """Strip arXiv field prefixes, cat: clauses, boolean operators, quotes, and parens."""
    text = str(raw_query or "").strip()
    if not text:
        return ""

    def _strip_syntax(s: str) -> str:
        s = _FIELD_PREFIX_RE.sub("", s)
        s = _BOOLEAN_OP_RE.sub(" ", s)
        s = s.replace('"', " ").replace("(", " ").replace(")", " ")
        return " ".join(s.split())

    without_cat = _CAT_CLAUSE_RE.sub(" ", text)
    cleaned = _strip_syntax(without_cat)
    if cleaned:
        return cleaned
    return _strip_syntax(text)


@dataclass
class RetryPolicy:
    max_retries: int = 2
    base_delay_s: float = 0.5
    max_delay_s: float = 4.0
    jitter: float = 0.25

    def is_retryable(self, error_type: str | None) -> bool:
        return error_type in RETRYABLE_ERROR_TYPES

    def compute_delay(
        self,
        attempt: int,
        retry_after_s: float | None = None,
        rng: random.Random | None = None,
    ) -> float:
        exp_delay = min(self.max_delay_s, self.base_delay_s * (2 ** max(0, attempt)))
        rand_impl = rng if rng is not None else random
        jitter_mult = 1.0 + rand_impl.uniform(-self.jitter, self.jitter)
        delay = max(0.0, exp_delay * jitter_mult)
        if retry_after_s is not None and retry_after_s > 0:
            cap = max(self.max_delay_s, 30.0)
            respected = min(float(retry_after_s), cap)
            if respected > delay:
                delay = respected
        return round(delay, 6)


class CircuitBreaker:
    """Per-tool circuit breaker: CLOSED -> OPEN -> HALF_OPEN -> CLOSED."""

    def __init__(
        self,
        failure_threshold: int = 3,
        recovery_timeout_s: float = 30.0,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        self.failure_threshold = failure_threshold
        self.recovery_timeout_s = recovery_timeout_s
        self.clock_fn = clock_fn
        self._state = "CLOSED"
        self._failure_count = 0
        self._opened_at: float | None = None

    @property
    def state(self) -> str:
        if self._state == "OPEN" and self._opened_at is not None:
            if (self.clock_fn() - self._opened_at) >= self.recovery_timeout_s:
                self._state = "HALF_OPEN"
        return self._state

    @property
    def failure_count(self) -> int:
        return self._failure_count

    def allow_request(self) -> bool:
        return self.state != "OPEN"

    def record_success(self) -> None:
        self._state = "CLOSED"
        self._failure_count = 0
        self._opened_at = None

    def record_failure(self) -> None:
        current = self.state
        if current == "HALF_OPEN":
            self._state = "OPEN"
            self._opened_at = self.clock_fn()
            self._failure_count = self.failure_threshold
            return
        self._failure_count += 1
        if self._failure_count >= self.failure_threshold:
            self._state = "OPEN"
            self._opened_at = self.clock_fn()


@dataclass
class _InjectedFault:
    mode: str
    remaining: int | None = None


class FaultInjector:
    """Deterministic synthetic fault injector for tools and internal adapters."""

    def __init__(self) -> None:
        self._faults: dict[str, _InjectedFault] = {}

    def inject_fault(self, tool_name: str, mode: str, count: int | None = None) -> None:
        if mode not in FAULT_MODES:
            raise ValueError(f"Unsupported fault mode {mode!r}. Expected one of {sorted(FAULT_MODES)}")
        if count is not None and count <= 0:
            self._faults.pop(tool_name, None)
            return
        self._faults[tool_name] = _InjectedFault(mode=mode, remaining=count)

    def clear(self, tool_name: str | None = None) -> None:
        if tool_name is None:
            self._faults.clear()
        else:
            self._faults.pop(tool_name, None)

    def consume_fault(self, tool_name: str) -> str | None:
        entry = self._faults.get(tool_name)
        if entry is None:
            return None
        mode = entry.mode
        if entry.remaining is not None:
            entry.remaining -= 1
            if entry.remaining <= 0:
                self._faults.pop(tool_name, None)
        return mode


def _synthetic_fault_result(tool_name: str, canonical_key: str, mode: str) -> ToolResult:
    mapping = {
        "http_503": ("http_5xx", "Injected fault: HTTP 503 Service Unavailable"),
        "http_429": ("http_429", "Injected fault: HTTP 429 Rate Limit Exceeded"),
        "timeout": ("timeout", "Injected fault: Request timed out"),
        "network_error": ("network_error", "Injected fault: Network connection error"),
        "parse_error": ("parse_error", "Injected fault: Malformed response payload"),
        "empty_result": ("not_found", "Injected fault: Empty tool result"),
    }
    error_type, error_msg = mapping.get(mode, ("network_error", f"Injected fault: {mode}"))
    return ToolResult(
        tool_name=tool_name,
        canonical_key=canonical_key,
        success=False,
        summary=f"{tool_name} failed ({error_type}): {error_msg}",
        error=error_msg,
        error_type=error_type,
        raw_payload={"injected_fault": mode},
    )


def _safe_int(val: Any, default: int) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


class ReliableToolExecutor:
    """Executes tools with retries, circuit breakers, fault injection, and fallbacks."""

    def __init__(
        self,
        registry: ToolRegistry,
        retry_policy: RetryPolicy | None = None,
        circuit_breakers: dict[str, CircuitBreaker] | None = None,
        fallback_map: dict[str, list[str]] | None = None,
        fault_injector: FaultInjector | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.registry = registry
        self.retry_policy = retry_policy or RetryPolicy()
        self.circuit_breakers: dict[str, CircuitBreaker] = (
            dict(circuit_breakers) if circuit_breakers is not None else {}
        )
        self.fallback_map: dict[str, list[str]] = (
            {k: list(v) for k, v in fallback_map.items()}
            if fallback_map is not None
            else {k: list(v) for k, v in DEFAULT_FALLBACK_MAP.items()}
        )
        self.fault_injector = fault_injector
        self.sleep_fn = sleep_fn

    def get_circuit_breaker(self, tool_name: str) -> CircuitBreaker:
        if tool_name not in self.circuit_breakers:
            self.circuit_breakers[tool_name] = CircuitBreaker()
        return self.circuit_breakers[tool_name]

    def _build_fallback_args(
        self,
        primary_tool: str,
        fallback_tool: str,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        safe_args = args if isinstance(args, dict) else {}
        if primary_tool == "arxiv" and fallback_tool == "openalex":
            max_res = min(max(1, _safe_int(safe_args.get("max_results"), 5)), 10)
            raw_sort = str(safe_args.get("sort_by") or "relevance").strip()
            if raw_sort in {"submittedDate", "lastUpdatedDate", "publication_date"}:
                oa_sort = "publication_date"
            elif raw_sort == "cited_by_count":
                oa_sort = "cited_by_count"
            else:
                oa_sort = "relevance"
            return {
                "query": _clean_academic_query(str(safe_args.get("query") or "")),
                "max_results": max_res,
                "sort_by": oa_sort,
            }
        if primary_tool in {"arxiv", "openalex"} and fallback_tool == "wikipedia":
            max_res = min(max(1, _safe_int(safe_args.get("max_results"), 3)), 3)
            return {
                "query": _clean_academic_query(str(safe_args.get("query") or "")),
                "max_results": max_res,
            }
        if primary_tool == "fred" and fallback_tool == "wikipedia":
            raw_query = str(safe_args.get("query") or "").strip()
            raw_sid = str(safe_args.get("series_id") or "").strip().upper()
            if raw_sid:
                from research_agent.tools.fred import FRED_SERIES_CATALOG

                catalog_entry = FRED_SERIES_CATALOG.get(raw_sid)
                if catalog_entry:
                    title = str(catalog_entry["title"])
                    desc_query = f"US {title} {raw_sid}" if "US" not in title and "U.S." not in title else f"{title} {raw_sid}"
                else:
                    desc_query = f"{raw_query} {raw_sid}".strip() if raw_query else raw_sid
            else:
                desc_query = raw_query or "US macroeconomic indicator"
            return {"query": desc_query, "max_results": 2}
        return dict(safe_args)

    def execute(
        self,
        tool_name: str,
        args: dict[str, Any],
        allow_fallback: bool = True,
    ) -> ToolResult:
        tool = self.registry.get(tool_name)
        if tool is None:
            return ToolResult(
                tool_name=tool_name,
                canonical_key="",
                success=False,
                summary=f"Unknown tool '{tool_name}'",
                error=f"Unknown tool: {tool_name}",
                error_type="unknown_tool",
            )

        safe_args = args if isinstance(args, dict) else {}
        canonical = tool.canonical_key(safe_args)
        cb = self.get_circuit_breaker(tool_name)
        start = time.perf_counter()

        primary_result: ToolResult
        if not cb.allow_request():
            primary_result = ToolResult(
                tool_name=tool_name,
                canonical_key=canonical,
                success=False,
                summary=f"Circuit breaker OPEN for '{tool_name}'",
                error=f"Circuit breaker is OPEN for tool '{tool_name}'",
                error_type="circuit_open",
                latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
            )
        else:
            primary_result = ToolResult(
                tool_name=tool_name,
                canonical_key=canonical,
                success=False,
                summary=f"{tool_name} failed",
                error="Unattempted execution",
                error_type="network_error",
            )
            for attempt in range(self.retry_policy.max_retries + 1):
                fault_mode = self.fault_injector.consume_fault(tool_name) if self.fault_injector else None
                if fault_mode is not None:
                    result = _synthetic_fault_result(tool_name, canonical, fault_mode)
                else:
                    result = tool.execute(safe_args)

                if result.success:
                    cb.record_success()
                    result.retries = attempt
                    result.latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
                    return result

                retry_after_s: float | None = None
                if isinstance(result.raw_payload, dict) and "retry_after_s" in result.raw_payload:
                    try:
                        retry_after_s = float(result.raw_payload["retry_after_s"])
                    except (TypeError, ValueError):
                        retry_after_s = None

                if attempt < self.retry_policy.max_retries and self.retry_policy.is_retryable(result.error_type):
                    delay = self.retry_policy.compute_delay(attempt, retry_after_s=retry_after_s)
                    if delay > 0:
                        self.sleep_fn(delay)
                    continue

                cb.record_failure()
                result.retries = attempt
                result.latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
                primary_result = result
                break

        if not primary_result.success and allow_fallback:
            fallback_attempts: list[dict[str, Any]] = []
            for fb_name in self.fallback_map.get(tool_name, []):
                if self.registry.get(fb_name) is None:
                    continue
                fb_args = self._build_fallback_args(tool_name, fb_name, safe_args)
                fb_result = self.execute(fb_name, fb_args, allow_fallback=False)
                if fb_result.success:
                    fb_retries = fb_result.retries
                    fb_result.fallback_used = True
                    fb_result.fallback_from = tool_name
                    fb_result.retries = primary_result.retries
                    fb_result.latency_ms = round((time.perf_counter() - start) * 1000.0, 2)

                    payload = (
                        dict(fb_result.raw_payload)
                        if isinstance(fb_result.raw_payload, dict)
                        else {"payload": fb_result.raw_payload}
                    )
                    payload["primary_error"] = primary_result.error
                    payload["primary_error_type"] = primary_result.error_type
                    payload["fallback_retries"] = fb_retries
                    if fallback_attempts:
                        payload["fallback_attempts"] = fallback_attempts
                    fb_result.raw_payload = payload

                    for item in fb_result.evidence:
                        item.metadata["fallback_from"] = tool_name
                    return fb_result
                fallback_attempts.append(
                    {
                        "tool_name": fb_name,
                        "error_type": fb_result.error_type,
                        "error": fb_result.error,
                        "retries": fb_result.retries,
                    }
                )
            if fallback_attempts:
                payload = (
                    dict(primary_result.raw_payload)
                    if isinstance(primary_result.raw_payload, dict)
                    else ({"payload": primary_result.raw_payload} if primary_result.raw_payload is not None else {})
                )
                payload["fallback_attempts"] = fallback_attempts
                primary_result.raw_payload = payload

        return primary_result
