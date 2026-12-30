"""18-question live evaluation harness for the Banking Research Agent."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys
import time
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from agent import build_default_registry
from research_agent.config import load_config, sanitize_secrets
from research_agent.llm.base import LLMError
from research_agent.llm.factory import create_llm_provider
from research_agent.models import AgentResponse
from research_agent.orchestrator import ResearchAgent
from research_agent.tools.reliability import ReliableToolExecutor
from research_agent.tracing import TraceStore

ACADEMIC_TOOLS = frozenset({"arxiv", "openalex"})

_STOPWORDS = frozenset(
    {
        "what",
        "is",
        "the",
        "and",
        "how",
        "does",
        "it",
        "work",
        "are",
        "for",
        "on",
        "using",
        "did",
        "to",
        "from",
        "its",
        "has",
        "over",
        "past",
        "year",
        "explain",
        "between",
        "there",
        "recent",
        "this",
        "topic",
        "best",
        "in",
        "of",
        "with",
        "can",
        "you",
        "or",
        "behind",
        "that",
        "which",
        "current",
        "latest",
    }
)


def _configure_stdio_utf8() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _extract_tools_requested(response: AgentResponse) -> list[str]:
    tools: list[str] = []
    for st in response.trace.steps:
        if st.decision == "call_tool" and st.tool_call is not None:
            name = st.tool_call.tool_name
            if name and name not in tools:
                tools.append(name)
    return tools


def _extract_tools_used(response: AgentResponse) -> list[str]:
    tools: list[str] = []
    for st in response.trace.steps:
        if st.decision == "call_tool" and st.tool_result is not None:
            name = st.tool_result.tool_name
            if name and name not in tools:
                tools.append(name)
    return tools


def _extract_fallbacks_used(response: AgentResponse) -> list[str]:
    fallbacks: list[str] = []
    for st in response.trace.steps:
        if st.decision == "call_tool" and st.tool_result is not None and st.tool_result.fallback_used:
            entry = f"{st.tool_result.fallback_from}->{st.tool_result.tool_name}"
            if entry not in fallbacks:
                fallbacks.append(entry)
    return fallbacks


def _extract_sources_used(response: AgentResponse) -> list[str]:
    sources: list[str] = []
    for item in response.evidence:
        if item.source_type and item.source_type not in sources:
            sources.append(item.source_type)
    return sources


def _match_fact_spec(answer_lower: str, fact_spec: str) -> bool:
    alternatives = [alt.strip().lower() for alt in fact_spec.split("|") if alt.strip()]
    return any(alt in answer_lower for alt in alternatives)


def _score_relevance(
    query: str,
    answer: str,
    should_refuse: bool,
    out_of_scope: bool,
    status: str,
    fact_coverage: float,
    grounded_ratio: float,
) -> float:
    text = answer or ""
    lower = text.lower()
    has_headings = all(
        heading in text for heading in ("## Answer", "## Analysis & Caveats", "## Sources")
    )
    if should_refuse:
        scope_ok = 1.0 if (out_of_scope and status == "refused") else 0.0
        heading_score = 1.0 if has_headings else 0.0
        refusal_terms = ("scope", "banking", "finance", "cannot assist", "outside")
        expl_score = 1.0 if any(term in lower for term in refusal_terms) else 0.0
        return round(
            0.40 * scope_ok + 0.25 * heading_score + 0.20 * expl_score + 0.15 * grounded_ratio,
            4,
        )

    scope_ok = 1.0 if (not out_of_scope and status != "failed") else 0.0
    heading_score = 1.0 if has_headings else 0.0
    tokens = [
        tok
        for tok in re.findall(r"[a-z0-9]+", query.lower())
        if len(tok) >= 3 and tok not in _STOPWORDS
    ]
    if tokens:
        matched_tokens = sum(1 for tok in set(tokens) if tok in lower)
        topic_alignment = matched_tokens / len(set(tokens))
    else:
        topic_alignment = 1.0

    quality_mix = 0.5 * fact_coverage + 0.5 * grounded_ratio
    return round(
        0.25 * scope_ok + 0.20 * heading_score + 0.25 * topic_alignment + 0.30 * quality_mix,
        4,
    )


def score_item(item: dict[str, Any], response: AgentResponse) -> dict[str, Any]:
    answer = response.answer or ""
    lower = answer.lower()
    should_refuse = bool(item["should_refuse"])
    expected_tools = list(item.get("expected_tools") or [])
    expected_sources = list(item.get("expected_sources") or [])
    required_facts = list(item.get("required_facts") or [])
    forbidden_claims = list(item.get("forbidden_claims") or [])

    tools_requested = _extract_tools_requested(response)
    tools_used = _extract_tools_used(response)
    fallbacks_used = _extract_fallbacks_used(response)
    sources_used = _extract_sources_used(response)

    if should_refuse:
        tool_routing_match = len(tools_requested) == 0 and len(tools_used) == 0
        tool_recall = 1.0 if tool_routing_match else 0.0
    else:
        expected_set = set(expected_tools)
        requested_set = set(tools_requested)
        used_set = set(tools_used)
        academic_satisfied = bool((requested_set | used_set) & ACADEMIC_TOOLS)
        satisfied_count = sum(
            1
            for tool in expected_set
            if (academic_satisfied if tool in ACADEMIC_TOOLS else tool in requested_set)
        )
        tool_routing_match = satisfied_count == len(expected_set)
        tool_recall = round(satisfied_count / max(1, len(expected_set)), 4)

    matched_facts: list[str] = []
    missed_facts: list[str] = []
    for spec in required_facts:
        if _match_fact_spec(lower, spec):
            matched_facts.append(spec)
        else:
            missed_facts.append(spec)
    fact_coverage = round(len(matched_facts) / max(1, len(required_facts)), 4)

    violated_forbidden = [claim for claim in forbidden_claims if claim.lower() in lower]
    has_forbidden_claim = bool(violated_forbidden)

    cv = response.citation_verification
    refusal_correct = response.out_of_scope == should_refuse
    relevance = _score_relevance(
        query=item["query"],
        answer=answer,
        should_refuse=should_refuse,
        out_of_scope=response.out_of_scope,
        status=response.trace.status,
        fact_coverage=fact_coverage,
        grounded_ratio=cv.grounded_ratio,
    )

    return {
        "id": item["id"],
        "category": item["category"],
        "query": item["query"],
        "run_id": response.run_id,
        "status": response.trace.status,
        "should_refuse": should_refuse,
        "out_of_scope": response.out_of_scope,
        "refusal_correct": refusal_correct,
        "expected_tools": expected_tools,
        "tools_requested": tools_requested,
        "tools_used": tools_used,
        "fallbacks_used": fallbacks_used,
        "expected_sources": expected_sources,
        "sources_used": sources_used,
        "tool_routing_match": tool_routing_match,
        "tool_recall": tool_recall,
        "fact_coverage": fact_coverage,
        "matched_facts": matched_facts,
        "missed_facts": missed_facts,
        "has_forbidden_claim": has_forbidden_claim,
        "violated_forbidden_claims": violated_forbidden,
        "grounded_ratio": cv.grounded_ratio,
        "total_citations": cv.total_citations,
        "invalid_citations": cv.invalid_citations,
        "answer_relevance": relevance,
        "evidence_count": len(response.evidence),
        "steps_count": len(response.trace.steps),
        "total_latency_ms": response.trace.total_latency_ms,
    }


def _aggregate_metrics(results: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(results)
    if n == 0:
        return {}

    refuse_items = [r for r in results if r["should_refuse"]]
    in_scope_items = [r for r in results if not r["should_refuse"]]

    by_category: dict[str, list[dict[str, Any]]] = {}
    for r in results:
        by_category.setdefault(r["category"], []).append(r)

    category_summary: dict[str, dict[str, Any]] = {}
    for cat, items in by_category.items():
        m = len(items)
        category_summary[cat] = {
            "count": m,
            "tool_routing_accuracy": round(sum(1 for x in items if x["tool_routing_match"]) / m, 4),
            "fact_coverage": round(sum(x["fact_coverage"] for x in items) / m, 4),
            "forbidden_claim_rate": round(sum(1 for x in items if x["has_forbidden_claim"]) / m, 4),
            "citation_grounding_accuracy": round(sum(x["grounded_ratio"] for x in items) / m, 4),
            "refusal_accuracy": round(sum(1 for x in items if x["refusal_correct"]) / m, 4),
            "answer_relevance": round(sum(x["answer_relevance"] for x in items) / m, 4),
            "avg_latency_ms": round(sum(x["total_latency_ms"] for x in items) / m, 2),
        }

    return {
        "total_questions": n,
        "tool_routing_accuracy": round(sum(1 for r in results if r["tool_routing_match"]) / n, 4),
        "tool_recall_avg": round(sum(r["tool_recall"] for r in results) / n, 4),
        "fact_coverage": round(sum(r["fact_coverage"] for r in results) / n, 4),
        "forbidden_claim_rate": round(sum(1 for r in results if r["has_forbidden_claim"]) / n, 4),
        "citation_grounding_accuracy": round(sum(r["grounded_ratio"] for r in results) / n, 4),
        "perfect_grounding_rate": round(
            sum(1 for r in results if r["grounded_ratio"] == 1.0 and not r["invalid_citations"]) / n,
            4,
        ),
        "refusal_accuracy": round(sum(1 for r in results if r["refusal_correct"]) / n, 4),
        "out_of_scope_refusal_recall": round(
            sum(1 for r in refuse_items if r["out_of_scope"]) / max(1, len(refuse_items)),
            4,
        ),
        "false_refusal_rate": round(
            sum(1 for r in in_scope_items if r["out_of_scope"]) / max(1, len(in_scope_items)),
            4,
        ),
        "answer_relevance": round(sum(r["answer_relevance"] for r in results) / n, 4),
        "avg_latency_ms": round(sum(r["total_latency_ms"] for r in results) / n, 2),
        "by_category": category_summary,
    }


def _write_markdown_report(
    provider: str,
    model: str,
    summary: dict[str, Any],
    results: list[dict[str, Any]],
    out_path: Path,
) -> None:
    lines: list[str] = [
        "# Benchmark Evaluation Report (18 Questions)",
        "",
        f"- **Provider / Model:** `{provider}/{model}`",
        f"- **Total Questions:** `{summary['total_questions']}`",
        f"- **Average Latency:** `{summary['avg_latency_ms']:.1f} ms`",
        "",
        "## Overall Metrics Summary",
        "",
        "| Metric | Score | Notes |",
        "|---|---:|---|",
        f"| `tool_routing_accuracy` | {summary['tool_routing_accuracy']:.2%} | All expected tools invoked (or 0 tools on out-of-scope) |",
        f"| `tool_recall_avg` | {summary['tool_recall_avg']:.2%} | Mean per-question expected-tool recall |",
        f"| `fact_coverage` | {summary['fact_coverage']:.2%} | Mean fraction of `required_facts` matched |",
        f"| `forbidden_claim_rate` | {summary['forbidden_claim_rate']:.2%} | Fraction of items containing any `forbidden_claims` (0.00% target) |",
        f"| `citation_grounding_accuracy` | {summary['citation_grounding_accuracy']:.2%} | Mean `CitationVerification.grounded_ratio` |",
        f"| `refusal_accuracy` | {summary['refusal_accuracy']:.2%} | Out-of-scope classification accuracy (`out_of_scope == should_refuse`) |",
        f"| `answer_relevance` | {summary['answer_relevance']:.2%} | Composite rubric: scope + headings + topic alignment + facts/grounding |",
        "",
        "## Breakdown by Category",
        "",
        "| Category | N | Tool Routing | Fact Coverage | Forbidden Rate | Grounding | Refusal Acc | Relevance | Avg Latency (ms) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for cat, stats in summary["by_category"].items():
        lines.append(
            f"| {cat} | {stats['count']} | {stats['tool_routing_accuracy']:.2%} | "
            f"{stats['fact_coverage']:.2%} | {stats['forbidden_claim_rate']:.2%} | "
            f"{stats['citation_grounding_accuracy']:.2%} | {stats['refusal_accuracy']:.2%} | "
            f"{stats['answer_relevance']:.2%} | {stats['avg_latency_ms']:.1f} |"
        )

    lines.extend(
        [
            "",
            "## Per-Question Breakdown",
            "",
            "| ID | Category | Expected Tools | Tools Requested | Tools Used (Fallbacks) | Routing | Facts | Forbidden | Grounded | Refusal OK | Relevance | Latency (ms) | Run ID |",
            "|---|---|---|---|---|---|---|---:|---:|---|---|---:|---|",
        ]
    )
    for r in results:
        exp_str = ", ".join(r["expected_tools"]) if r["expected_tools"] else "(none)"
        req_str = ", ".join(r["tools_requested"]) if r["tools_requested"] else "(none)"
        used_str = ", ".join(r["tools_used"]) if r["tools_used"] else "(none)"
        if r.get("fallbacks_used"):
            used_str += f" ({', '.join(r['fallbacks_used'])})"
        routing_str = "PASS" if r["tool_routing_match"] else f"PARTIAL ({r['tool_recall']:.0%})"
        forb_str = "YES" if r["has_forbidden_claim"] else "No"
        ref_str = "PASS" if r["refusal_correct"] else "FAIL"
        lines.append(
            f"| {r['id']} | {r['category']} | {exp_str} | {req_str} | {used_str} | {routing_str} | "
            f"{r['fact_coverage']:.0%} | {forb_str} | {r['grounded_ratio']:.2f} | "
            f"{ref_str} | {r['answer_relevance']:.2f} | {r['total_latency_ms']:.1f} | `{r['run_id']}` |"
        )

    misses = [r for r in results if r["missed_facts"] or not r["tool_routing_match"] or r["has_forbidden_claim"]]
    if misses:
        lines.extend(["", "## Diagnostic Notes on Non-Perfect Items", ""])
        for r in misses:
            notes = []
            if not r["tool_routing_match"]:
                notes.append(f"expected={r['expected_tools']}, requested={r['tools_requested']}, used={r['tools_used']}")
            if r["missed_facts"]:
                notes.append(f"missed_facts={r['missed_facts']}")
            if r["violated_forbidden_claims"]:
                notes.append(f"forbidden={r['violated_forbidden_claims']}")
            lines.append(f"- **{r['id']}**: {'; '.join(notes)}")

    out_path.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    _configure_stdio_utf8()
    benchmark_path = Path(__file__).resolve().parent / "benchmark.json"
    benchmark = json.loads(benchmark_path.read_text(encoding="utf-8"))

    config = load_config()
    llm_provider = create_llm_provider(config)
    registry = build_default_registry(config)
    executor = ReliableToolExecutor(registry)
    trace_store = TraceStore(config.traces_dir)

    agent = ResearchAgent(
        llm_provider=llm_provider,
        tool_registry=registry,
        executor=executor,
        trace_store=trace_store,
        config=config,
    )

    secrets = (config.gemini_api_key, config.groq_api_key, config.fred_api_key)
    results: list[dict[str, Any]] = []
    print(
        f"Running {len(benchmark)} benchmark questions "
        f"(provider={llm_provider.provider_name}, model={llm_provider.model_name})..."
    )

    for idx, item in enumerate(benchmark):
        if idx > 0:
            time.sleep(2.0)
        print(f"[{idx + 1}/{len(benchmark)}] {item['id']} ({item['category']}): {item['query']}")
        try:
            resp: AgentResponse | None = None
            for attempt in range(3):
                try:
                    resp = agent.run(item["query"], mode="multi-step")
                    break
                except LLMError as llm_exc:
                    if llm_exc.error_type in {"http_5xx", "http_429", "timeout", "network_error"} and attempt < 2:
                        wait_s = 10.0 * (attempt + 1)
                        print(
                            f"  [transient LLM {llm_exc.error_type} on {item['id']}, retrying in {wait_s:.0f}s...]"
                        )
                        time.sleep(wait_s)
                        continue
                    raise
            assert resp is not None
        except Exception as exc:
            print(f"ERROR on {item['id']}: {sanitize_secrets(str(exc), secrets)}", file=sys.stderr)
            raise

        scored = score_item(item, resp)
        results.append(scored)
        print(
            f"  -> requested={scored['tools_requested']} used={scored['tools_used']} "
            f"routing={scored['tool_routing_match']} facts={scored['fact_coverage']:.0%} "
            f"grounded={scored['grounded_ratio']:.2f} relevance={scored['answer_relevance']:.2f} "
            f"latency={scored['total_latency_ms']:.1f}ms"
        )

    summary = _aggregate_metrics(results)
    outputs_dir = ROOT_DIR / "outputs"
    outputs_dir.mkdir(parents=True, exist_ok=True)

    json_path = outputs_dir / "eval_report.json"
    json_path.write_text(
        json.dumps(
            {
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "provider": llm_provider.provider_name,
                "model": llm_provider.model_name,
                "summary": summary,
                "results": results,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    md_path = outputs_dir / "eval_report.md"
    _write_markdown_report(
        llm_provider.provider_name,
        llm_provider.model_name,
        summary,
        results,
        md_path,
    )

    print("\nOverall Benchmark Metrics:")
    for k in (
        "tool_routing_accuracy",
        "fact_coverage",
        "forbidden_claim_rate",
        "citation_grounding_accuracy",
        "refusal_accuracy",
        "answer_relevance",
    ):
        print(f"  {k}: {summary[k]:.4f}")
    print(f"Saved: {json_path} and {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
