"""100% offline tests for ResearchAgent orchestrator and verify_citations."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from research_agent.config import Config
from research_agent.llm.base import LLMError
from research_agent.models import EvidenceItem, ToolResult
from research_agent.orchestrator import (
    AgentState,
    ResearchAgent,
    _normalize_sources_markdown,
    verify_citations,
)
from research_agent.tools.arxiv import ArxivTool
from research_agent.tools.fred import FredTool
from research_agent.tools.openalex import OpenAlexTool
from research_agent.tools.registry import ToolRegistry
from research_agent.tools.reliability import (
    CircuitBreaker,
    FaultInjector,
    ReliableToolExecutor,
    RetryPolicy,
)
from research_agent.tools.wikipedia import WikipediaTool
from research_agent.tracing import TraceStore
from tests.conftest import (
    FakeLLMProvider,
    make_arxiv_transport,
    make_fred_transport,
    make_openalex_transport,
    make_wikipedia_transport,
)


def _build_offline_registry(
    wiki_client: httpx.Client,
    arxiv_client: httpx.Client,
    fred_client: httpx.Client,
) -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(WikipediaTool(client=wiki_client))
    registry.register(ArxivTool(client=arxiv_client, min_interval_s=0.0))
    registry.register(FredTool(client=fred_client))
    return registry


# ---------------------------------------------------------------------------
# ResearchAgent orchestration tests
# ---------------------------------------------------------------------------


def test_agent_multi_step_iterative_refinement_completed(tmp_traces_dir: Path) -> None:
    llm = FakeLLMProvider(
        json_responses=[
            {
                "action": "call_tool",
                "reasoning": "Get Basel III definition from Wikipedia.",
                "tool_name": "wikipedia",
                "tool_args": {"query": "Basel III", "max_results": 1},
            },
            {
                "action": "call_tool",
                "reasoning": "Fetch US unemployment rate from FRED for macro context.",
                "tool_name": "fred",
                "tool_args": {"series_id": "UNRATE"},
            },
            {
                "action": "synthesize",
                "reasoning": "Both regulatory and macro evidence retrieved.",
            },
        ],
        text_responses=[
            "## Answer\nBasel III sets bank capital standards [1], while UNRATE is 4.1% [2].\n\n"
            "## Analysis & Caveats\nCombined conceptual and macro sources.\n\n"
            "## Sources\n1. [Basel III](https://en.wikipedia.org/wiki/Basel_III)\n"
            "2. [Unemployment Rate (UNRATE)](https://fred.stlouisfed.org/series/UNRATE)"
        ],
    )
    store = TraceStore(tmp_traces_dir)
    with (
        httpx.Client(transport=make_wikipedia_transport()) as wiki_c,
        httpx.Client(transport=make_arxiv_transport()) as arxiv_c,
        httpx.Client(transport=make_fred_transport()) as fred_c,
    ):
        registry = _build_offline_registry(wiki_c, arxiv_c, fred_c)
        executor = ReliableToolExecutor(registry, sleep_fn=lambda _: None)
        agent = ResearchAgent(llm, registry, executor, trace_store=store, config=Config(traces_dir=str(tmp_traces_dir)))
        resp = agent.run("Explain Basel III and US unemployment", mode="multi-step")

    assert resp.trace.status == "completed"
    assert resp.out_of_scope is False
    assert [e.id for e in resp.evidence] == ["1", "2"]
    assert [s.decision for s in resp.trace.steps] == ["call_tool", "call_tool", "synthesize"]
    assert resp.citation_verification.grounded_ratio == 1.0
    assert resp.citation_verification.valid_citations == [1, 2]
    # Step 2 planner prompt should contain evidence [1] from step 0
    assert "Basel III" in llm.json_calls[1]["user_prompt"]
    assert store.get_trace(resp.run_id) is not None


def test_agent_multi_step_budget_exhaustion_sets_max_steps_reached() -> None:
    llm = FakeLLMProvider(
        json_responses=[
            {
                "action": "call_tool",
                "reasoning": "Search Wikipedia first.",
                "tool_name": "wikipedia",
                "tool_args": {"query": "Basel III", "max_results": 1},
            },
            {
                "action": "call_tool",
                "reasoning": "Search arXiv next.",
                "tool_name": "arxiv",
                "tool_args": {"query": "Basel III liquidity", "max_results": 1},
            },
        ],
        text_responses=[
            "## Answer\nBasel III [1] and recent academic work [2].\n\n"
            "## Analysis & Caveats\nSynthesized at step budget.\n\n"
            "## Sources\n1. https://en.wikipedia.org/wiki/Basel_III\n2. https://arxiv.org/abs/2401.01234"
        ],
    )
    with (
        httpx.Client(transport=make_wikipedia_transport()) as wiki_c,
        httpx.Client(transport=make_arxiv_transport()) as arxiv_c,
        httpx.Client(transport=make_fred_transport()) as fred_c,
    ):
        registry = _build_offline_registry(wiki_c, arxiv_c, fred_c)
        executor = ReliableToolExecutor(registry, sleep_fn=lambda _: None)
        agent = ResearchAgent(llm, registry, executor)
        resp = agent.run("Basel III and academic liquidity papers", mode="multi-step", max_steps=2)

    assert resp.trace.status == "max_steps_reached"
    assert len(resp.trace.steps) == 2
    assert len(resp.evidence) == 2


def test_agent_single_pass_batch_emits_1_to_1_step_traces() -> None:
    llm = FakeLLMProvider(
        json_responses=[
            {
                "action": "call_tool",
                "reasoning": "Batch Wikipedia and FRED in step 0.",
                "tool_calls": [
                    {"tool_name": "wikipedia", "tool_args": {"query": "Basel III", "max_results": 1}},
                    {"tool_name": "fred", "tool_args": {"series_id": "UNRATE"}},
                ],
            }
        ],
        text_responses=[
            "## Answer\nBasel III [1] alongside UNRATE 4.1% [2].\n\n"
            "## Analysis & Caveats\nSingle-pass batch.\n\n"
            "## Sources\n1. https://en.wikipedia.org/wiki/Basel_III\n2. https://fred.stlouisfed.org/series/UNRATE"
        ],
    )
    with (
        httpx.Client(transport=make_wikipedia_transport()) as wiki_c,
        httpx.Client(transport=make_arxiv_transport()) as arxiv_c,
        httpx.Client(transport=make_fred_transport()) as fred_c,
    ):
        registry = _build_offline_registry(wiki_c, arxiv_c, fred_c)
        executor = ReliableToolExecutor(registry, sleep_fn=lambda _: None)
        agent = ResearchAgent(llm, registry, executor)
        resp = agent.run("Basel III and unemployment", mode="single-pass")

    assert resp.trace.status == "completed"
    assert len(llm.json_calls) == 1
    assert len(llm.text_calls) == 1
    assert len(resp.trace.steps) == 2
    assert all(st.step_index == 0 and st.decision == "call_tool" for st in resp.trace.steps)
    assert resp.trace.steps[0].tool_call.tool_name == "wikipedia"
    assert resp.trace.steps[1].tool_call.tool_name == "fred"
    assert [e.id for e in resp.evidence] == ["1", "2"]


def test_agent_deduplication_blocks_repeat_calls_across_aliases() -> None:
    fred_requests = 0

    def count_fred(req: httpx.Request) -> None:
        nonlocal fred_requests
        fred_requests += 1

    llm = FakeLLMProvider(
        json_responses=[
            {
                "action": "call_tool",
                "reasoning": "Fetch UNRATE by series_id.",
                "tool_name": "fred",
                "tool_args": {"series_id": "UNRATE"},
            },
            {
                "action": "call_tool",
                "reasoning": "Try NL query for US unemployment rate (same canonical key!).",
                "tool_name": "fred",
                "tool_args": {"query": "US unemployment rate"},
            },
            {
                "action": "synthesize",
                "reasoning": "Duplicate blocked; synthesize with retrieved UNRATE data.",
            },
        ],
        text_responses=[
            "## Answer\nUS unemployment rate (UNRATE) is 4.1% [1].\n\n"
            "## Analysis & Caveats\nFRED data.\n\n"
            "## Sources\n1. https://fred.stlouisfed.org/series/UNRATE"
        ],
    )
    with (
        httpx.Client(transport=make_wikipedia_transport()) as wiki_c,
        httpx.Client(transport=make_arxiv_transport()) as arxiv_c,
        httpx.Client(transport=make_fred_transport(on_request=count_fred)) as fred_c,
    ):
        registry = _build_offline_registry(wiki_c, arxiv_c, fred_c)
        executor = ReliableToolExecutor(registry, sleep_fn=lambda _: None)
        agent = ResearchAgent(llm, registry, executor)
        resp = agent.run("What is US unemployment?")

    assert fred_requests == 1
    assert [st.decision for st in resp.trace.steps] == ["call_tool", "duplicate_blocked", "synthesize"]
    assert "Duplicate tool call blocked" in llm.json_calls[2]["user_prompt"]
    assert resp.trace.status == "completed"


def test_agent_out_of_scope_refusal() -> None:
    llm = FakeLLMProvider(
        json_responses=[
            {
                "action": "refuse",
                "reasoning": "Restaurant recommendations are outside banking/finance scope.",
                "refusal_reason": "I only handle banking, financial regulation, macroeconomics, and academic research.",
            }
        ],
        text_responses=[],
    )
    with (
        httpx.Client(transport=make_wikipedia_transport()) as wiki_c,
        httpx.Client(transport=make_arxiv_transport()) as arxiv_c,
        httpx.Client(transport=make_fred_transport()) as fred_c,
    ):
        registry = _build_offline_registry(wiki_c, arxiv_c, fred_c)
        executor = ReliableToolExecutor(registry, sleep_fn=lambda _: None)
        agent = ResearchAgent(llm, registry, executor)
        resp = agent.run("Best pizza in NYC?")

    assert resp.out_of_scope is True
    assert resp.trace.status == "refused"
    assert resp.evidence == []
    assert len(llm.text_calls) == 0
    assert resp.citation_verification.grounded_ratio == 1.0
    assert resp.citation_verification.total_citations == 0
    assert "## Answer" in resp.answer


def test_agent_unknown_tool_handled_cleanly_and_recovers() -> None:
    llm = FakeLLMProvider(
        json_responses=[
            {
                "action": "call_tool",
                "reasoning": "Try nonexistent bloomberg tool.",
                "tool_name": "bloomberg",
                "tool_args": {"query": "Basel III"},
            },
            {
                "action": "call_tool",
                "reasoning": "Fall back to wikipedia.",
                "tool_name": "wikipedia",
                "tool_args": {"query": "Basel III", "max_results": 1},
            },
            {"action": "synthesize", "reasoning": "Have Wikipedia evidence."},
        ],
        text_responses=[
            "## Answer\nBasel III is an international regulatory accord [1].\n\n"
            "## Analysis & Caveats\nRecovered after unknown tool.\n\n"
            "## Sources\n1. https://en.wikipedia.org/wiki/Basel_III"
        ],
    )
    with (
        httpx.Client(transport=make_wikipedia_transport()) as wiki_c,
        httpx.Client(transport=make_arxiv_transport()) as arxiv_c,
        httpx.Client(transport=make_fred_transport()) as fred_c,
    ):
        registry = _build_offline_registry(wiki_c, arxiv_c, fred_c)
        executor = ReliableToolExecutor(registry, sleep_fn=lambda _: None)
        agent = ResearchAgent(llm, registry, executor)
        resp = agent.run("What is Basel III?")

    assert resp.trace.steps[0].tool_result is not None
    assert resp.trace.steps[0].tool_result.error_type == "unknown_tool"
    assert "unknown_tool" in llm.json_calls[1]["user_prompt"]
    assert resp.trace.status == "completed"


def test_agent_empty_evidence_synthesis_honest_caveat() -> None:
    llm = FakeLLMProvider(
        json_responses=[
            {
                "action": "call_tool",
                "reasoning": "Query Wikipedia.",
                "tool_name": "wikipedia",
                "tool_args": {"query": "Basel III"},
            },
            {"action": "synthesize", "reasoning": "Tool failed; report inability honestly."},
        ],
        text_responses=[
            "## Answer\nNo external tool evidence could be retrieved for this query.\n\n"
            "## Analysis & Caveats\nWikipedia returned HTTP 503.\n\n"
            "## Sources\nNo sources retrieved."
        ],
    )
    with (
        httpx.Client(transport=make_wikipedia_transport(search_status=503)) as wiki_c,
        httpx.Client(transport=make_arxiv_transport()) as arxiv_c,
        httpx.Client(transport=make_fred_transport()) as fred_c,
    ):
        registry = _build_offline_registry(wiki_c, arxiv_c, fred_c)
        executor = ReliableToolExecutor(
            registry,
            retry_policy=RetryPolicy(max_retries=0),
            sleep_fn=lambda _: None,
        )
        agent = ResearchAgent(llm, registry, executor)
        resp = agent.run("What is Basel III?")

    assert resp.evidence == []
    assert resp.citation_verification.grounded_ratio == 1.0
    assert "Do NOT fabricate facts" in llm.text_calls[0]["system_prompt"]
    assert resp.trace.status == "completed"


def test_agent_fatal_llm_error_persists_failed_trace_and_raises(tmp_traces_dir: Path) -> None:
    secret = "gem_secret_token_999"
    llm = FakeLLMProvider(
        json_responses=[
            LLMError(f"Upstream quota error for key={secret}", provider="gemini", error_type="http_429")
        ],
    )
    store = TraceStore(tmp_traces_dir)
    cfg = Config(gemini_api_key=secret, traces_dir=str(tmp_traces_dir))
    with (
        httpx.Client(transport=make_wikipedia_transport()) as wiki_c,
        httpx.Client(transport=make_arxiv_transport()) as arxiv_c,
        httpx.Client(transport=make_fred_transport()) as fred_c,
    ):
        registry = _build_offline_registry(wiki_c, arxiv_c, fred_c)
        executor = ReliableToolExecutor(registry, sleep_fn=lambda _: None)
        agent = ResearchAgent(llm, registry, executor, trace_store=store, config=cfg)
        with pytest.raises(LLMError):
            agent.run("What is Basel III?")

    traces = store.list_traces()
    assert len(traces) == 1
    assert traces[0]["status"] == "failed"
    assert secret not in str(traces[0]["metadata"])
    assert "key=***" in traces[0]["metadata"]["error"]


def test_agent_coerces_tool_name_action_to_call_tool() -> None:
    llm = FakeLLMProvider(
        json_responses=[
            {
                "action": "arxiv",
                "reasoning": "Search arXiv for credit risk papers.",
                "tool_args": {"query": "credit risk"},
            },
            {"action": "synthesize", "reasoning": "Synthesize retrieved arXiv paper."},
        ],
        text_responses=[
            "## Answer\nMachine learning improves credit risk scoring [1].\n\n"
            "## Analysis & Caveats\nBased on arXiv preprint.\n\n"
            "## Sources\n1. https://arxiv.org/abs/2401.01234"
        ],
    )
    with (
        httpx.Client(transport=make_wikipedia_transport()) as wiki_c,
        httpx.Client(transport=make_arxiv_transport()) as arxiv_c,
        httpx.Client(transport=make_fred_transport()) as fred_c,
    ):
        registry = _build_offline_registry(wiki_c, arxiv_c, fred_c)
        executor = ReliableToolExecutor(registry, sleep_fn=lambda _: None)
        agent = ResearchAgent(llm, registry, executor)
        resp = agent.run("Credit risk ML papers")

    assert resp.trace.status == "completed"
    assert resp.trace.steps[0].decision == "call_tool"
    assert resp.trace.steps[0].tool_call is not None
    assert resp.trace.steps[0].tool_call.tool_name == "arxiv"
    assert len(resp.evidence) == 1
    assert resp.evidence[0].source_type == "arxiv"


# ---------------------------------------------------------------------------
# verify_citations tests
# ---------------------------------------------------------------------------


def _sample_evidence() -> list[EvidenceItem]:
    return [
        EvidenceItem(
            id="1",
            source_type="wikipedia",
            title="Basel III",
            url="https://en.wikipedia.org/wiki/Basel_III",
            snippet="Basel III snippet.",
        ),
        EvidenceItem(
            id="2",
            source_type="fred",
            title="UNRATE",
            url="https://fred.stlouisfed.org/series/UNRATE",
            snippet="UNRATE snippet.",
        ),
    ]


def test_verify_citations_valid_multi_and_ignores_years_and_md_links() -> None:
    ev = _sample_evidence()
    answer = (
        "Following the [2008] financial crisis, [Basel III](https://en.wikipedia.org/wiki/Basel_III) "
        "introduced higher capital buffers [1], while macro rates are tracked via FRED [1, 2].\n"
        "Sources: https://fred.stlouisfed.org/series/UNRATE/"
    )
    cv = verify_citations(answer, ev)
    assert cv.total_citations == 3
    assert cv.valid_citations == [1, 2]
    assert cv.invalid_citations == []
    assert cv.uncited_evidence_ids == []
    assert cv.grounded_ratio == 1.0
    assert cv.warnings == []


def test_verify_citations_flags_out_of_range_and_ungrounded_urls() -> None:
    ev = _sample_evidence()
    answer = "Fact [1], bad ref [9] and [99], plus fake https://evil.example.com/fake."
    cv = verify_citations(answer, ev)
    assert cv.valid_citations == [1]
    assert cv.invalid_citations == [9, 99]
    assert cv.uncited_evidence_ids == ["2"]
    assert cv.grounded_ratio == pytest.approx(0.25)  # 1 valid / (3 refs + 1 bad url)
    assert any("Out-of-range citation" in w for w in cv.warnings)
    assert any("Ungrounded URL" in w for w in cv.warnings)


def test_verify_citations_zero_citations_with_evidence_gives_zero_ratio() -> None:
    ev = _sample_evidence()
    cv = verify_citations("Basel III sets capital buffers without any citations.", ev)
    assert cv.grounded_ratio == 0.0
    assert cv.uncited_evidence_ids == ["1", "2"]
    assert any("No inline citations" in w for w in cv.warnings)


def test_verify_citations_balanced_parentheses_in_wikipedia_url() -> None:
    wiki_url = "https://en.wikipedia.org/wiki/Neural_network_(machine_learning)"
    ev = [
        EvidenceItem(
            id="1",
            source_type="wikipedia",
            title="Neural network (machine learning)",
            url=wiki_url,
            snippet="Neural network overview.",
        )
    ]
    answer = (
        f"See [Neural network]({wiki_url}) [1] "
        f"(reference: {wiki_url}).\n"
        f"Standalone: {wiki_url}"
    )
    cv = verify_citations(answer, ev)
    assert cv.valid_citations == [1]
    assert cv.invalid_citations == []
    assert cv.grounded_ratio == 1.0
    assert cv.warnings == []


# ---------------------------------------------------------------------------
# Phase 5: Deduplication, Fallback Seen-Calls, Planner Feedback, OpenAlex
# ---------------------------------------------------------------------------


def test_append_evidence_deduplicates_by_url_identifier_and_title() -> None:
    registry = ToolRegistry()
    agent = ResearchAgent(FakeLLMProvider(), registry, ReliableToolExecutor(registry))
    state = AgentState(query="Basel III", mode="multi-step")

    first = ToolResult(
        tool_name="wikipedia",
        canonical_key="query=basel iii|max=3",
        success=True,
        summary="ok",
        evidence=[
            EvidenceItem(
                id="",
                source_type="wikipedia",
                title="Basel III",
                url="https://en.wikipedia.org/wiki/Basel_III",
                snippet="First.",
                identifier="123456",
            ),
            EvidenceItem(
                id="",
                source_type="arxiv",
                title="Credit Risk ML",
                url="",
                snippet="Second by id.",
                identifier="2401.01234",
            ),
            EvidenceItem(
                id="",
                source_type="openalex",
                title="Post Quantum   Banking",
                url="",
                snippet="Third by title.",
                identifier="",
            ),
        ],
    )
    added1, skipped1 = agent._append_evidence(state, first)
    assert (added1, skipped1) == (3, 0)
    assert [e.id for e in state.evidence_store] == ["1", "2", "3"]

    # Second batch: all duplicates via trailing slash/punct, identifier case, title whitespace
    second = ToolResult(
        tool_name="wikipedia",
        canonical_key="query=basel 3|max=3",
        success=True,
        summary="ok",
        evidence=[
            EvidenceItem(
                id="",
                source_type="wikipedia",
                title="Basel III dup",
                url="https://en.wikipedia.org/wiki/Basel_III/.",
                snippet="Dup URL.",
                identifier="999999",
            ),
            EvidenceItem(
                id="",
                source_type="arxiv",
                title="Different Title",
                url="",
                snippet="Dup id.",
                identifier="2401.01234",
            ),
            EvidenceItem(
                id="",
                source_type="openalex",
                title="post quantum banking",
                url="",
                snippet="Dup title.",
                identifier="",
            ),
            EvidenceItem(
                id="",
                source_type="fred",
                title="UNRATE",
                url="https://fred.stlouisfed.org/series/UNRATE",
                snippet="Unique new item.",
                identifier="UNRATE",
            ),
        ],
    )
    added2, skipped2 = agent._append_evidence(state, second)
    assert (added2, skipped2) == (1, 3)
    assert [e.id for e in state.evidence_store] == ["1", "2", "3", "4"]
    assert state.evidence_store[3].identifier == "UNRATE"


def test_dispatch_fallback_records_fallback_seen_call_and_planner_feedback() -> None:
    injector = FaultInjector()
    injector.inject_fault("arxiv", "http_503")

    registry = ToolRegistry()
    with (
        httpx.Client(transport=make_arxiv_transport()) as arxiv_c,
        httpx.Client(transport=make_openalex_transport()) as oa_c,
        httpx.Client(transport=make_wikipedia_transport()) as wiki_c,
    ):
        registry.register(ArxivTool(client=arxiv_c, min_interval_s=0.0))
        registry.register(OpenAlexTool(client=oa_c))
        registry.register(WikipediaTool(client=wiki_c))

        # Threshold=1 so arxiv circuit breaker opens immediately after failure
        executor = ReliableToolExecutor(
            registry,
            retry_policy=RetryPolicy(max_retries=0),
            circuit_breakers={"arxiv": CircuitBreaker(failure_threshold=1, recovery_timeout_s=60.0)},
            fault_injector=injector,
            sleep_fn=lambda _: None,
        )
        llm = FakeLLMProvider()
        agent = ResearchAgent(llm, registry, executor)
        state = AgentState(query="credit risk transformers", mode="multi-step")

        step0 = agent._dispatch_tool_call(
            state,
            step_index=0,
            reasoning="Query arxiv",
            tool_name="arxiv",
            tool_args={"query": "credit risk transformers", "max_results": 5},
        )
        assert step0.tool_result is not None
        assert step0.tool_result.fallback_used is True
        assert step0.tool_result.tool_name == "openalex"
        assert ("arxiv", "query=credit risk transformers|max=5|sort=relevance") in state.seen_calls
        assert ("openalex", step0.tool_result.canonical_key) in state.seen_calls

        # Dispatching exact openalex call next is blocked as duplicate
        step1 = agent._dispatch_tool_call(
            state,
            step_index=1,
            reasoning="Try openalex directly with same args",
            tool_name="openalex",
            tool_args={"query": "credit risk transformers", "max_results": 5},
        )
        assert step1.decision == "duplicate_blocked"

        # Simulate a second successful tool call returning only duplicate items
        dup_step = agent._dispatch_tool_call(
            state,
            step_index=2,
            reasoning="Try openalex sorted by cited_by_count returning same DOI",
            tool_name="openalex",
            tool_args={"query": "credit risk transformers", "max_results": 5, "sort_by": "cited_by_count"},
        )
        assert dup_step.tool_result is not None
        assert dup_step.tool_result.success is True
        assert state.step_evidence_counts[2] == (0, 1)

        _, user_prompt = agent._build_planner_prompts(state, step_index=3, max_steps=4)
        assert "fallback from arxiv -> openalex" in user_prompt
        assert "primary_error=http_5xx" in user_prompt
        assert "arxiv circuit=OPEN" in user_prompt
        assert "0 new evidence items (1 duplicate(s) skipped)" in user_prompt


def test_build_planner_prompts_safe_when_executor_lacks_get_circuit_breaker() -> None:
    class MinimalExecutor:
        def execute(self, tool_name: str, args: dict) -> ToolResult:
            return ToolResult(
                tool_name=tool_name,
                canonical_key="query=basel|max=1",
                success=False,
                summary="failed",
                error="boom",
                error_type="http_5xx",
            )

    registry = ToolRegistry()
    with httpx.Client(transport=make_wikipedia_transport()) as wiki_c:
        registry.register(WikipediaTool(client=wiki_c))
        agent = ResearchAgent(FakeLLMProvider(), registry, MinimalExecutor())  # type: ignore[arg-type]
        state = AgentState(query="Basel III", mode="multi-step")
        agent._dispatch_tool_call(
            state,
            step_index=0,
            reasoning="Try wiki",
            tool_name="wikipedia",
            tool_args={"query": "Basel III", "max_results": 1},
        )
        sys_prompt, user_prompt = agent._build_planner_prompts(state, step_index=1, max_steps=4)

    assert "FAILED (http_5xx)" in user_prompt
    assert "openalex" in sys_prompt


def test_agent_coerces_openalex_action_to_call_tool() -> None:
    llm = FakeLLMProvider(
        json_responses=[
            {
                "action": "openalex",
                "reasoning": "Search OpenAlex directly.",
                "tool_args": {"query": "credit risk"},
            },
            {"action": "synthesize", "reasoning": "Done."},
        ],
        text_responses=[
            "## Answer\nTransformers aid credit risk scoring [1].\n\n"
            "## Analysis & Caveats\nOpenAlex paper.\n\n"
            "## Sources\n1. https://doi.org/10.1016/j.jbankfin.2024.107001"
        ],
    )
    registry = ToolRegistry()
    with (
        httpx.Client(transport=make_wikipedia_transport()) as wiki_c,
        httpx.Client(transport=make_arxiv_transport()) as arxiv_c,
        httpx.Client(transport=make_openalex_transport()) as oa_c,
        httpx.Client(transport=make_fred_transport()) as fred_c,
    ):
        registry.register(WikipediaTool(client=wiki_c))
        registry.register(ArxivTool(client=arxiv_c, min_interval_s=0.0))
        registry.register(OpenAlexTool(client=oa_c))
        registry.register(FredTool(client=fred_c))
        executor = ReliableToolExecutor(registry, sleep_fn=lambda _: None)
        agent = ResearchAgent(llm, registry, executor)
        resp = agent.run("Credit risk papers")

    assert resp.trace.status == "completed"
    assert resp.trace.steps[0].decision == "call_tool"
    assert resp.trace.steps[0].tool_call is not None
    assert resp.trace.steps[0].tool_call.tool_name == "openalex"
    assert resp.evidence[0].source_type == "openalex"


def test_append_evidence_backfills_published_date_on_duplicate_url() -> None:
    registry = ToolRegistry()
    agent = ResearchAgent(FakeLLMProvider(), registry, ReliableToolExecutor(registry))
    state = AgentState(query="Basel III", mode="multi-step")

    initial = ToolResult(
        tool_name="wikipedia",
        canonical_key="query=basel iii|max=2",
        success=True,
        summary="ok",
        evidence=[
            EvidenceItem(
                id="",
                source_type="wikipedia",
                title="Capital requirement",
                url="https://en.wikipedia.org/wiki/Capital_requirement",
                snippet="No date initially.",
                identifier="654321",
                published_date=None,
            ),
            EvidenceItem(
                id="",
                source_type="wikipedia",
                title="Basel III",
                url="https://en.wikipedia.org/wiki/Basel_III",
                snippet="Already dated.",
                identifier="123456",
                published_date="2025-11-12",
            ),
        ],
    )
    assert agent._append_evidence(state, initial) == (2, 0)
    assert state.evidence_store[0].published_date is None

    duplicate_with_dates = ToolResult(
        tool_name="wikipedia",
        canonical_key="query=capital requirement|max=2",
        success=True,
        summary="ok",
        evidence=[
            EvidenceItem(
                id="",
                source_type="wikipedia",
                title="Capital requirement",
                url="https://en.wikipedia.org/wiki/Capital_requirement/",
                snippet="Now has date.",
                identifier="654321",
                published_date="2026-01-15",
            ),
            EvidenceItem(
                id="",
                source_type="wikipedia",
                title="Basel III",
                url="https://en.wikipedia.org/wiki/Basel_III",
                snippet="Different incoming date should not overwrite.",
                identifier="123456",
                published_date="2026-02-01",
            ),
        ],
    )
    assert agent._append_evidence(state, duplicate_with_dates) == (0, 2)
    assert state.evidence_store[0].published_date == "2026-01-15"
    assert state.evidence_store[1].published_date == "2025-11-12"


def test_normalize_sources_markdown_and_agent_run_bulleted_sources() -> None:
    raw_concatenated = (
        "## Answer\nBasel III sets capital rules [1] while UNRATE is 4.1% [2].\n\n"
        "## Analysis & Caveats\nCombined sources.\n\n"
        "## Sources\n"
        "[1] Basel III — https://en.wikipedia.org/wiki/Basel_III "
        "[2] Unemployment Rate (UNRATE) — https://fred.stlouisfed.org/series/UNRATE\n"
    )
    normalized = _normalize_sources_markdown(raw_concatenated)
    sources_section = normalized.split("## Sources\n", 1)[1].strip().splitlines()
    assert sources_section == [
        "- [1] Basel III — https://en.wikipedia.org/wiki/Basel_III",
        "- [2] Unemployment Rate (UNRATE) — https://fred.stlouisfed.org/series/UNRATE",
    ]

    llm = FakeLLMProvider(
        json_responses=[
            {
                "action": "call_tool",
                "reasoning": "Get Basel III and UNRATE.",
                "tool_calls": [
                    {"tool_name": "wikipedia", "tool_args": {"query": "Basel III", "max_results": 1}},
                    {"tool_name": "fred", "tool_args": {"series_id": "UNRATE"}},
                ],
            }
        ],
        text_responses=[
            "## Answer\nBasel III sets capital standards [1] and UNRATE is 4.1% [2].\n\n"
            "## Analysis & Caveats\nOffline synthesis.\n\n"
            "## Sources\n"
            "[1] Basel III — 123456, 2025-11-12, https://en.wikipedia.org/wiki/Basel_III "
            "[2] Unemployment Rate (UNRATE) — UNRATE, 2025-04-01, https://fred.stlouisfed.org/series/UNRATE"
        ],
    )
    registry = ToolRegistry()
    with (
        httpx.Client(transport=make_wikipedia_transport()) as wiki_c,
        httpx.Client(transport=make_fred_transport()) as fred_c,
    ):
        registry.register(WikipediaTool(client=wiki_c))
        registry.register(FredTool(client=fred_c))
        executor = ReliableToolExecutor(registry, sleep_fn=lambda _: None)
        agent = ResearchAgent(llm, registry, executor)
        resp = agent.run("Basel III and UNRATE", mode="single-pass")

    lines = resp.answer.split("## Sources\n", 1)[1].strip().splitlines()
    assert lines == [
        "- [1] Basel III — 123456, 2025-11-12, https://en.wikipedia.org/wiki/Basel_III",
        "- [2] Unemployment Rate (UNRATE) — UNRATE, 2025-04-01, https://fred.stlouisfed.org/series/UNRATE",
    ]
    assert resp.citation_verification.grounded_ratio == 1.0
    assert resp.citation_verification.valid_citations == [1, 2]
    assert resp.citation_verification.invalid_citations == []
