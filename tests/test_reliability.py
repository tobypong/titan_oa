"""Offline unit tests for RetryPolicy, CircuitBreaker, FaultInjector, and ReliableToolExecutor."""

from __future__ import annotations

import random

import httpx
import pytest

from research_agent.models import ToolResult
from research_agent.tools.arxiv import ArxivTool
from research_agent.tools.base import BaseTool
from research_agent.tools.fred import FredTool
from research_agent.tools.openalex import OpenAlexTool
from research_agent.tools.registry import ToolRegistry
from research_agent.tools.reliability import (
    DEFAULT_FALLBACK_MAP,
    CircuitBreaker,
    FaultInjector,
    ReliableToolExecutor,
    RetryPolicy,
    _clean_academic_query,
)
from research_agent.tools.wikipedia import WikipediaTool
from tests.conftest import (
    FakeClock,
    make_arxiv_transport,
    make_fred_transport,
    make_openalex_transport,
    make_wikipedia_transport,
)


# ---------------------------------------------------------------------------
# RetryPolicy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error_type,expected",
    [
        ("http_429", True),
        ("http_5xx", True),
        ("timeout", True),
        ("network_error", True),
        ("parse_error", False),
        ("validation_error", False),
        ("http_4xx", False),
        ("not_found", False),
        ("unknown_tool", False),
        ("circuit_open", False),
        (None, False),
    ],
)
def test_retry_policy_is_retryable(error_type: str | None, expected: bool) -> None:
    policy = RetryPolicy()
    assert policy.max_retries == 2
    assert policy.max_delay_s == 4.0
    assert policy.is_retryable(error_type) is expected


def test_default_fallback_map_and_clean_academic_query() -> None:
    assert DEFAULT_FALLBACK_MAP == {
        "arxiv": ["openalex", "wikipedia"],
        "openalex": ["wikipedia"],
        "fred": ["wikipedia"],
    }

    assert (
        _clean_academic_query('all:"credit risk" AND (ti:machine OR abs:learning) ANDNOT au:Smith cat:q-fin.RM')
        == "credit risk machine learning Smith"
    )
    assert (
        _clean_academic_query('co:journal jr:jbf rn:1234 id:2401.01234 "post-quantum" and banking or finance')
        == "journal jbf 1234 2401.01234 post-quantum and banking or finance"
    )
    # Only cat: clause -> falls back to stripping prefix rather than returning empty string
    assert _clean_academic_query("cat:q-fin.RM") == "q-fin.RM"
    assert _clean_academic_query("   ") == ""


def test_retry_policy_exponential_backoff_jitter_and_retry_after() -> None:
    policy = RetryPolicy(max_retries=3, base_delay_s=0.5, max_delay_s=2.0, jitter=0.2)
    rng = random.Random(42)

    d0 = policy.compute_delay(0, rng=rng)
    d1 = policy.compute_delay(1, rng=rng)
    d2 = policy.compute_delay(2, rng=rng)
    d5 = policy.compute_delay(5, rng=rng)

    assert 0.4 <= d0 <= 0.6
    assert 0.8 <= d1 <= 1.2
    assert 1.6 <= d2 <= 2.4
    assert 1.6 <= d5 <= 2.4  # capped at max_delay_s=2.0 +/- 20% jitter

    # Retry-After larger than computed backoff is respected
    assert policy.compute_delay(0, retry_after_s=5.0, rng=random.Random(1)) == 5.0
    # Very large Retry-After is capped at max(max_delay_s, 30.0)
    assert policy.compute_delay(0, retry_after_s=120.0, rng=random.Random(1)) == 30.0


# ---------------------------------------------------------------------------
# CircuitBreaker
# ---------------------------------------------------------------------------


def test_circuit_breaker_closed_open_half_open_closed_and_reopen(fake_clock: FakeClock) -> None:
    cb = CircuitBreaker(failure_threshold=2, recovery_timeout_s=10.0, clock_fn=fake_clock)
    assert cb.state == "CLOSED"
    assert cb.allow_request() is True

    cb.record_failure()
    assert cb.state == "CLOSED"
    assert cb.allow_request() is True

    cb.record_failure()
    assert cb.state == "OPEN"
    assert cb.allow_request() is False

    # Not yet past recovery_timeout_s
    fake_clock.advance(9.9)
    assert cb.state == "OPEN"
    assert cb.allow_request() is False

    # Transitions to HALF_OPEN once recovery_timeout_s elapses
    fake_clock.advance(0.1)
    assert cb.state == "HALF_OPEN"
    assert cb.allow_request() is True

    # Failed probe in HALF_OPEN immediately re-opens circuit
    cb.record_failure()
    assert cb.state == "OPEN"
    assert cb.allow_request() is False

    # Wait again -> HALF_OPEN -> probe succeeds -> CLOSED
    fake_clock.advance(10.0)
    assert cb.state == "HALF_OPEN"
    cb.record_success()
    assert cb.state == "CLOSED"
    assert cb.failure_count == 0
    assert cb.allow_request() is True


# ---------------------------------------------------------------------------
# ReliableToolExecutor + FaultInjector
# ---------------------------------------------------------------------------


def test_executor_recovers_from_transient_503_and_counts_retries() -> None:
    injector = FaultInjector()
    injector.inject_fault("wikipedia", "http_503", count=2)
    sleeps: list[float] = []

    registry = ToolRegistry()
    wiki_transport = make_wikipedia_transport()
    with httpx.Client(transport=wiki_transport) as wiki_client:
        registry.register(WikipediaTool(client=wiki_client))
        executor = ReliableToolExecutor(
            registry=registry,
            retry_policy=RetryPolicy(max_retries=3, base_delay_s=0.1, jitter=0.0),
            fault_injector=injector,
            sleep_fn=sleeps.append,
        )
        result = executor.execute("wikipedia", {"query": "Basel III", "max_results": 1})

    assert result.success is True
    assert result.retries == 2
    assert result.fallback_used is False
    assert sleeps == [0.1, 0.2]


def test_executor_arxiv_to_wikipedia_fallback() -> None:
    injector = FaultInjector()
    injector.inject_fault("arxiv", "http_503")  # persistent fault

    wiki_queries: list[str] = []

    def record_wiki(req: httpx.Request) -> None:
        if req.url.params.get("list") == "search":
            wiki_queries.append(req.url.params.get("srsearch", ""))

    registry = ToolRegistry()
    with (
        httpx.Client(transport=make_arxiv_transport()) as arxiv_client,
        httpx.Client(transport=make_wikipedia_transport(on_request=record_wiki)) as wiki_client,
    ):
        registry.register(ArxivTool(client=arxiv_client, min_interval_s=0.0))
        registry.register(WikipediaTool(client=wiki_client))
        executor = ReliableToolExecutor(
            registry=registry,
            retry_policy=RetryPolicy(max_retries=1, base_delay_s=0.01, jitter=0.0),
            fault_injector=injector,
            sleep_fn=lambda _: None,
        )
        result = executor.execute("arxiv", {"query": "Basel III capital adequacy", "max_results": 5})

    assert result.success is True
    assert result.tool_name == "wikipedia"
    assert result.fallback_used is True
    assert result.fallback_from == "arxiv"
    assert result.retries == 1
    assert result.raw_payload["primary_error_type"] == "http_5xx"
    assert "primary_error" in result.raw_payload
    assert all(item.metadata.get("fallback_from") == "arxiv" for item in result.evidence)
    assert wiki_queries == ["Basel III capital adequacy"]


def test_executor_fred_to_wikipedia_fallback_maps_series_id() -> None:
    injector = FaultInjector()
    injector.inject_fault("fred", "timeout")

    wiki_queries: list[str] = []

    def record_wiki(req: httpx.Request) -> None:
        if req.url.params.get("list") == "search":
            wiki_queries.append(req.url.params.get("srsearch", ""))

    registry = ToolRegistry()
    with (
        httpx.Client(transport=make_fred_transport()) as fred_client,
        httpx.Client(transport=make_wikipedia_transport(on_request=record_wiki)) as wiki_client,
    ):
        registry.register(FredTool(client=fred_client))
        registry.register(WikipediaTool(client=wiki_client))
        executor = ReliableToolExecutor(
            registry=registry,
            retry_policy=RetryPolicy(max_retries=1, base_delay_s=0.01, jitter=0.0),
            fault_injector=injector,
            sleep_fn=lambda _: None,
        )
        result = executor.execute("fred", {"series_id": "UNRATE"})

    assert result.success is True
    assert result.tool_name == "wikipedia"
    assert result.fallback_used is True
    assert result.fallback_from == "fred"
    assert result.raw_payload["primary_error_type"] == "timeout"
    assert wiki_queries == ["US Unemployment Rate UNRATE"]


def test_executor_circuit_open_triggers_immediate_fallback_without_calling_primary(
    fake_clock: FakeClock,
) -> None:
    primary_calls = 0

    class CountingArxivTool(BaseTool):
        name = "arxiv"
        description = "counting stub"
        input_schema = {"type": "object", "properties": {"query": {"type": "string"}}}

        def canonical_key(self, args: dict) -> str:
            return f"query={args.get('query', '')}"

        def execute(self, args: dict) -> ToolResult:
            nonlocal primary_calls
            primary_calls += 1
            return ToolResult(
                tool_name="arxiv",
                canonical_key=self.canonical_key(args),
                success=False,
                summary="fail",
                error="boom",
                error_type="http_5xx",
            )

    cb = CircuitBreaker(failure_threshold=1, recovery_timeout_s=60.0, clock_fn=fake_clock)
    cb.record_failure()
    assert cb.state == "OPEN"

    registry = ToolRegistry()
    registry.register(CountingArxivTool())
    with httpx.Client(transport=make_wikipedia_transport()) as wiki_client:
        registry.register(WikipediaTool(client=wiki_client))
        executor = ReliableToolExecutor(
            registry=registry,
            circuit_breakers={"arxiv": cb},
            sleep_fn=lambda _: None,
        )
        result = executor.execute("arxiv", {"query": "Basel III"})

    assert primary_calls == 0
    assert result.success is True
    assert result.tool_name == "wikipedia"
    assert result.fallback_used is True
    assert result.fallback_from == "arxiv"
    assert result.raw_payload["primary_error_type"] == "circuit_open"


def test_executor_unknown_tool_returns_unknown_tool_error() -> None:
    registry = ToolRegistry()
    executor = ReliableToolExecutor(registry=registry, sleep_fn=lambda _: None)
    result = executor.execute("nonexistent_tool", {"query": "test"})

    assert result.success is False
    assert result.error_type == "unknown_tool"
    assert "nonexistent_tool" in (result.error or "")


def test_executor_non_retryable_fault_does_not_retry() -> None:
    injector = FaultInjector()
    injector.inject_fault("wikipedia", "parse_error", count=1)
    sleeps: list[float] = []

    registry = ToolRegistry()
    with httpx.Client(transport=make_wikipedia_transport()) as wiki_client:
        registry.register(WikipediaTool(client=wiki_client))
        executor = ReliableToolExecutor(
            registry=registry,
            retry_policy=RetryPolicy(max_retries=3, base_delay_s=0.5),
            fault_injector=injector,
            sleep_fn=sleeps.append,
        )
        result = executor.execute("wikipedia", {"query": "Basel III"})

    assert result.success is False
    assert result.error_type == "parse_error"
    assert result.retries == 0
    assert sleeps == []


def test_executor_arxiv_to_openalex_fallback_and_query_cleaning() -> None:
    injector = FaultInjector()
    injector.inject_fault("arxiv", "http_429")

    oa_queries: list[dict[str, str]] = []

    def on_oa_req(req: httpx.Request) -> None:
        if "api.openalex.org" in str(req.url):
            oa_queries.append(dict(req.url.params))

    registry = ToolRegistry()
    with (
        httpx.Client(transport=make_arxiv_transport()) as arxiv_c,
        httpx.Client(transport=make_openalex_transport(on_request=on_oa_req)) as oa_c,
        httpx.Client(transport=make_wikipedia_transport()) as wiki_c,
    ):
        registry.register(ArxivTool(client=arxiv_c, min_interval_s=0.0))
        registry.register(OpenAlexTool(client=oa_c))
        registry.register(WikipediaTool(client=wiki_c))
        executor = ReliableToolExecutor(
            registry=registry,
            retry_policy=RetryPolicy(max_retries=1, base_delay_s=0.01, jitter=0.0),
            fault_injector=injector,
            sleep_fn=lambda _: None,
        )
        result = executor.execute(
            "arxiv",
            {
                "query": 'all:"credit risk" AND ti:transformers cat:q-fin.RM',
                "max_results": 4,
                "sort_by": "submittedDate",
            },
        )

    assert result.success is True
    assert result.tool_name == "openalex"
    assert result.fallback_used is True
    assert result.fallback_from == "arxiv"
    assert result.raw_payload["primary_error_type"] == "http_429"
    assert len(oa_queries) == 1
    assert oa_queries[0]["search"] == "credit risk transformers"
    assert oa_queries[0]["per-page"] == "4"
    assert oa_queries[0]["sort"] == "publication_date:desc"
    assert all(item.metadata.get("fallback_from") == "arxiv" for item in result.evidence)


def test_executor_cascades_arxiv_to_openalex_to_wikipedia_when_both_fail() -> None:
    injector = FaultInjector()
    injector.inject_fault("arxiv", "http_503")
    injector.inject_fault("openalex", "http_503")

    wiki_queries: list[str] = []

    def on_wiki_req(req: httpx.Request) -> None:
        if req.url.params.get("list") == "search":
            wiki_queries.append(req.url.params.get("srsearch", ""))

    registry = ToolRegistry()
    with (
        httpx.Client(transport=make_arxiv_transport()) as arxiv_c,
        httpx.Client(transport=make_openalex_transport()) as oa_c,
        httpx.Client(transport=make_wikipedia_transport(on_request=on_wiki_req)) as wiki_c,
    ):
        registry.register(ArxivTool(client=arxiv_c, min_interval_s=0.0))
        registry.register(OpenAlexTool(client=oa_c))
        registry.register(WikipediaTool(client=wiki_c))
        executor = ReliableToolExecutor(
            registry=registry,
            retry_policy=RetryPolicy(max_retries=1, base_delay_s=0.01, jitter=0.0),
            fault_injector=injector,
            sleep_fn=lambda _: None,
        )
        result = executor.execute(
            "arxiv",
            {"query": "all:post-quantum AND all:cryptography", "max_results": 5},
        )

    assert result.success is True
    assert result.tool_name == "wikipedia"
    assert result.fallback_used is True
    assert result.fallback_from == "arxiv"
    assert result.raw_payload["primary_error_type"] == "http_5xx"
    attempts = result.raw_payload["fallback_attempts"]
    assert len(attempts) == 1
    assert attempts[0]["tool_name"] == "openalex"
    assert attempts[0]["error_type"] == "http_5xx"
    assert wiki_queries == ["post-quantum cryptography"]
    assert all(item.metadata.get("fallback_from") == "arxiv" for item in result.evidence)
