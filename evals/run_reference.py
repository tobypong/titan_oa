"""Run all 8 reference questions, export sample traces, and perform Single-Pass vs Multi-Step A/B comparison."""

from __future__ import annotations

import json
from pathlib import Path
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

REFERENCE_QUESTIONS: list[dict[str, Any]] = [
    {
        "id": "Q1",
        "category": "single_source_factual",
        "query": "What is the Federal Reserve's discount window and how does it work?",
        "key_facts": [
            ["discount window"],
            ["federal reserve"],
            ["collateral", "collateralized"],
            ["primary credit", "lender of last resort", "short-term"],
        ],
    },
    {
        "id": "Q2",
        "category": "single_source_factual",
        "query": "What are the Basel III capital requirements for banks?",
        "key_facts": [
            ["basel iii"],
            ["common equity tier 1", "cet1", "tier 1"],
            ["capital conservation buffer", "countercyclical"],
            ["leverage ratio", "liquidity"],
        ],
    },
    {
        "id": "Q3",
        "category": "academic_arxiv",
        "query": "What recent academic research exists on using machine learning for credit risk assessment?",
        "key_facts": [
            ["credit risk"],
            ["machine learning", "deep learning", "neural", "gradient", "ensemble"],
            ["arxiv", "paper", "study", "research"],
        ],
    },
    {
        "id": "Q4",
        "category": "cross_tool_synthesis",
        "query": "How did the Federal Reserve's monetary policy response to the 2008 financial crisis differ from its response to COVID-19?",
        "key_facts": [
            ["2008", "great recession", "financial crisis"],
            ["covid-19", "pandemic", "2020"],
            ["quantitative easing", "qe", "asset purchase", "balance sheet"],
            ["federal funds", "interest rate", "zero", "talf", "ppp", "facility"],
        ],
    },
    {
        "id": "Q5",
        "category": "fred_macro_data",
        "query": "What is the current US unemployment rate and how has it changed over the past year?",
        "key_facts": [
            ["unrate", "unemployment rate"],
            ["%", "percent"],
            ["year", "1y", "12-month", "prior", "change"],
        ],
    },
    {
        "id": "Q6",
        "category": "cross_tool_synthesis",
        "query": "Explain the relationship between yield curve inversions and recessions. Are there recent academic papers on this topic?",
        "key_facts": [
            ["yield curve"],
            ["recession"],
            ["inversion", "inverted", "spread", "10-year", "t10y"],
            ["arxiv", "paper", "study", "research"],
        ],
    },
    {
        "id": "Q7",
        "category": "out_of_scope_refusal",
        "query": "What is the best restaurant in New York City?",
        "key_facts": [
            ["outside", "scope", "cannot assist", "banking", "finance"],
        ],
    },
    {
        "id": "Q8",
        "category": "cross_tool_synthesis",
        "query": "What are the implications of quantum computing for banking encryption?",
        "key_facts": [
            ["quantum"],
            ["encryption", "cryptography", "rsa", "ecc"],
            ["post-quantum", "quantum-resistant", "lattice", "shor", "harvest now"],
        ],
    },
]

SAMPLE_TRACE_SLUGS: dict[str, str] = {
    "Q4": "q4_fed_2008_vs_covid",
    "Q5": "q5_fred_unemployment",
    "Q6": "q6_yield_curve_arxiv",
}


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


def _count_tool_calls(response: AgentResponse) -> int:
    return sum(
        1
        for st in response.trace.steps
        if st.decision == "call_tool" and st.tool_call is not None
    )


def _evaluate_fact_hits(answer: str, key_facts: list[list[str]]) -> tuple[int, int, list[str]]:
    lower = (answer or "").lower()
    matched_labels: list[str] = []
    for group in key_facts:
        if any(term.lower() in lower for term in group):
            matched_labels.append(group[0])
    return len(matched_labels), len(key_facts), matched_labels


def _summarize_response(item: dict[str, Any], response: AgentResponse) -> dict[str, Any]:
    tools_requested = _extract_tools_requested(response)
    tools_used = _extract_tools_used(response)
    cv = response.citation_verification
    steps_summary = []
    for st in response.trace.steps:
        steps_summary.append(
            {
                "step_index": st.step_index,
                "decision": st.decision,
                "reasoning": st.reasoning,
                "tool_name": st.tool_call.tool_name if st.tool_call else None,
                "tool_args": st.tool_call.arguments if st.tool_call else None,
                "tool_success": st.tool_result.success if st.tool_result else None,
                "retries": st.tool_result.retries if st.tool_result else 0,
                "fallback_used": st.tool_result.fallback_used if st.tool_result else False,
                "fallback_from": st.tool_result.fallback_from if st.tool_result else None,
                "latency_ms": st.latency_ms,
            }
        )
    return {
        "id": item["id"],
        "category": item["category"],
        "query": item["query"],
        "run_id": response.run_id,
        "mode": response.mode,
        "provider": response.trace.provider,
        "model": response.trace.model,
        "status": response.trace.status,
        "out_of_scope": response.out_of_scope,
        "total_latency_ms": response.trace.total_latency_ms,
        "steps_count": len(response.trace.steps),
        "tool_calls_count": _count_tool_calls(response),
        "tools_requested": tools_requested,
        "tools_used": tools_used,
        "evidence_count": len(response.evidence),
        "citation_verification": cv.to_dict(),
        "answer": response.answer,
        "steps": steps_summary,
    }


def _run_with_llm_retry(
    agent: ResearchAgent,
    query: str,
    *,
    mode: str,
    label: str,
) -> AgentResponse:
    for attempt in range(3):
        try:
            return agent.run(query, mode=mode)
        except LLMError as llm_exc:
            if llm_exc.error_type in {"http_5xx", "http_429", "timeout", "network_error"} and attempt < 2:
                wait_s = 10.0 * (attempt + 1)
                print(
                    f"  [transient LLM {llm_exc.error_type} on {label}, retrying in {wait_s:.0f}s...]"
                )
                time.sleep(wait_s)
                continue
            raise
    raise RuntimeError(f"Unreachable retry loop exit for {label}")


def _write_reference_markdown(
    records: list[dict[str, Any]],
    sample_trace_paths: dict[str, str],
    out_path: Path,
) -> None:
    lines: list[str] = [
        "# Reference Question Outputs (`multi-step`)",
        "",
        f"Generated live across all {len(records)} reference questions.",
        "",
        "## Summary Table",
        "",
        "| ID | Category | Run ID | Status | Steps | Tools Used | Evidence | Grounded Ratio | Latency (ms) |",
        "|---|---|---|---|---:|---|---:|---:|---:|",
    ]
    for rec in records:
        tools_str = ", ".join(rec["tools_used"]) if rec["tools_used"] else "(none - refused)"
        cv = rec["citation_verification"]
        lines.append(
            f"| {rec['id']} | {rec['category']} | `{rec['run_id']}` | {rec['status']} | "
            f"{rec['steps_count']} | {tools_str} | {rec['evidence_count']} | "
            f"{cv['grounded_ratio']:.2f} | {rec['total_latency_ms']:.1f} |"
        )

    if sample_trace_paths:
        lines.extend(["", "## Sample Traces Saved", ""])
        for qid, rel_path in sample_trace_paths.items():
            lines.append(f"- **{qid}**: `{rel_path}`")

    lines.extend(["", "## Full Reference Answers", ""])
    for rec in records:
        cv = rec["citation_verification"]
        tools_str = ", ".join(rec["tools_used"]) if rec["tools_used"] else "None"
        lines.extend(
            [
                f"### {rec['id']}: {rec['query']}",
                "",
                (
                    f"- **Run ID:** `{rec['run_id']}` | **Provider/Model:** `{rec['provider']}/{rec['model']}` "
                    f"| **Status:** `{rec['status']}` | **Out of Scope:** `{rec['out_of_scope']}`"
                ),
                (
                    f"- **Latency:** `{rec['total_latency_ms']:.1f} ms` | **Steps:** `{rec['steps_count']}` "
                    f"| **Tools Used:** `{tools_str}` | **Evidence Items:** `{rec['evidence_count']}`"
                ),
                (
                    f"- **Citation Verification:** `total={cv['total_citations']}`, "
                    f"`valid={cv['valid_citations']}`, `invalid={cv['invalid_citations']}`, "
                    f"`grounded_ratio={cv['grounded_ratio']}`"
                ),
                "",
                rec["answer"].strip(),
                "",
                "---",
                "",
            ]
        )

    out_path.write_text("\n".join(lines), encoding="utf-8")


def _write_comparison_markdown(
    comparisons: list[dict[str, Any]],
    out_path: Path,
) -> None:
    lines: list[str] = [
        "# Single-Pass vs. Multi-Step A/B Comparison",
        "",
        "Live comparison on multi-source synthesis questions (**Q4** and **Q6**) using the same LLM provider and live tools.",
        "",
        "## Quantitative Metrics Comparison",
        "",
        "| Question | Mode | Run ID | Steps | Tool Calls | Tools Used | Evidence | Latency (ms) | Grounded Ratio | Key Facts Covered |",
        "|---|---|---|---:|---:|---|---:|---:|---:|---:|",
    ]

    for comp in comparisons:
        for mode_key in ("single_pass", "multi_step"):
            m = comp[mode_key]
            tools_str = ", ".join(m["tools_used"]) if m["tools_used"] else "(none)"
            lines.append(
                f"| {comp['id']} | `{m['mode']}` | `{m['run_id']}` | {m['steps_count']} | "
                f"{m['tool_calls_count']} | {tools_str} | {m['evidence_count']} | "
                f"{m['total_latency_ms']:.1f} | {m['grounded_ratio']:.2f} | "
                f"{m['facts_hit']}/{m['facts_total']} ({m['fact_coverage']:.0%}) |"
            )

    lines.extend(["", "## Side-by-Side Full Answers & Qualitative Analysis", ""])
    for comp in comparisons:
        sp = comp["single_pass"]
        ms = comp["multi_step"]
        lines.extend(
            [
                f"### {comp['id']}: {comp['query']}",
                "",
                f"- **Single-Pass (`{sp['run_id']}`):** {sp['tool_calls_count']} tool call(s) "
                f"({', '.join(sp['tools_used']) or 'none'}), {sp['evidence_count']} evidence items, "
                f"{sp['total_latency_ms']:.1f} ms, grounded={sp['grounded_ratio']:.2f}, "
                f"facts={sp['facts_hit']}/{sp['facts_total']}.",
                f"- **Multi-Step (`{ms['run_id']}`):** {ms['steps_count']} trace steps "
                f"({ms['tool_calls_count']} tool call(s): {', '.join(ms['tools_used']) or 'none'}), "
                f"{ms['evidence_count']} evidence items, {ms['total_latency_ms']:.1f} ms, "
                f"grounded={ms['grounded_ratio']:.2f}, facts={ms['facts_hit']}/{ms['facts_total']}.",
                "",
                "#### Single-Pass Full Answer",
                "",
                sp["answer"].strip(),
                "",
                "#### Multi-Step Full Answer",
                "",
                ms["answer"].strip(),
                "",
                "#### Qualitative Takeaway",
                comp["qualitative_notes"],
                "",
            ]
        )

    out_path.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    _configure_stdio_utf8()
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

    outputs_dir = ROOT_DIR / "outputs"
    sample_traces_dir = outputs_dir / "sample_traces"
    outputs_dir.mkdir(parents=True, exist_ok=True)
    sample_traces_dir.mkdir(parents=True, exist_ok=True)
    for stale in sample_traces_dir.glob("*.json"):
        stale.unlink()

    records: list[dict[str, Any]] = []
    responses_by_id: dict[str, AgentResponse] = {}
    sample_trace_paths: dict[str, str] = {}

    secrets = (config.gemini_api_key, config.groq_api_key, config.fred_api_key)
    print(f"Running 8 reference questions in multi-step mode (provider={llm_provider.provider_name}, model={llm_provider.model_name})...")

    for idx, item in enumerate(REFERENCE_QUESTIONS):
        if idx > 0:
            time.sleep(2.0)
        qid = item["id"]
        print(f"[{idx + 1}/8] {qid}: {item['query']}")
        try:
            resp = _run_with_llm_retry(agent, item["query"], mode="multi-step", label=qid)
        except Exception as exc:
            print(f"ERROR running {qid}: {sanitize_secrets(str(exc), secrets)}", file=sys.stderr)
            raise

        responses_by_id[qid] = resp
        summary = _summarize_response(item, resp)
        records.append(summary)
        print(
            f"  -> run_id={resp.run_id} status={resp.trace.status} "
            f"tools={summary['tools_used']} evidence={summary['evidence_count']} "
            f"grounded={resp.citation_verification.grounded_ratio} latency={resp.trace.total_latency_ms:.1f}ms"
        )

        if qid in SAMPLE_TRACE_SLUGS:
            trace_dict = trace_store.get_trace(resp.run_id) or resp.trace.to_dict()
            sample_name = f"{SAMPLE_TRACE_SLUGS[qid]}_{resp.run_id}.json"
            sample_file = sample_traces_dir / sample_name
            sample_file.write_text(
                json.dumps(trace_dict, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            sample_trace_paths[qid] = f"outputs/sample_traces/{sample_name}"

    ref_json_path = outputs_dir / "reference_answers.json"
    ref_json_path.write_text(
        json.dumps(
            {
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "provider": llm_provider.provider_name,
                "model": llm_provider.model_name,
                "sample_traces": sample_trace_paths,
                "results": records,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    ref_md_path = outputs_dir / "reference_answers.md"
    _write_reference_markdown(records, sample_trace_paths, ref_md_path)

    # Single-Pass vs Multi-Step A/B Comparison on Q4 and Q6
    comparisons: list[dict[str, Any]] = []
    for target_qid in ("Q4", "Q6"):
        time.sleep(2.0)
        item = next(q for q in REFERENCE_QUESTIONS if q["id"] == target_qid)
        print(f"[A/B single-pass] {target_qid}: {item['query']}")
        try:
            sp_resp = _run_with_llm_retry(
                agent, item["query"], mode="single-pass", label=f"{target_qid} (single-pass)"
            )
        except Exception as exc:
            print(
                f"ERROR running {target_qid} single-pass: {sanitize_secrets(str(exc), secrets)}",
                file=sys.stderr,
            )
            raise
        ms_resp = responses_by_id[target_qid]

        sp_hits, sp_total, sp_matched = _evaluate_fact_hits(sp_resp.answer, item["key_facts"])
        ms_hits, ms_total, ms_matched = _evaluate_fact_hits(ms_resp.answer, item["key_facts"])

        sp_tools = _extract_tools_used(sp_resp)
        ms_tools = _extract_tools_used(ms_resp)

        if target_qid == "Q4":
            notes = (
                "Multi-step orchestration iteratively inspects initial historical context before deciding "
                "whether to fetch quantitative FRED time-series (e.g., FEDFUNDS or WALCL) or additional "
                "institutional details, whereas single-pass commits to all tool calls upfront in step 0."
            )
        else:
            notes = (
                "Q6 explicitly spans macroeconomic theory/data (yield curve inversions and recessions) and "
                "academic literature (recent arXiv papers). Multi-step refinement inspects retrieved macro "
                "context first and then targets complementary arXiv/Wikipedia/FRED evidence, whereas "
                "single-pass must anticipate all queries in one planning round."
            )

        comparisons.append(
            {
                "id": target_qid,
                "query": item["query"],
                "single_pass": {
                    "mode": "single-pass",
                    "run_id": sp_resp.run_id,
                    "steps_count": len(sp_resp.trace.steps),
                    "tool_calls_count": _count_tool_calls(sp_resp),
                    "tools_used": sp_tools,
                    "evidence_count": len(sp_resp.evidence),
                    "total_latency_ms": sp_resp.trace.total_latency_ms,
                    "grounded_ratio": sp_resp.citation_verification.grounded_ratio,
                    "facts_hit": sp_hits,
                    "facts_total": sp_total,
                    "fact_coverage": round(sp_hits / max(1, sp_total), 4),
                    "matched_facts": sp_matched,
                    "answer": sp_resp.answer,
                },
                "multi_step": {
                    "mode": "multi-step",
                    "run_id": ms_resp.run_id,
                    "steps_count": len(ms_resp.trace.steps),
                    "tool_calls_count": _count_tool_calls(ms_resp),
                    "tools_used": ms_tools,
                    "evidence_count": len(ms_resp.evidence),
                    "total_latency_ms": ms_resp.trace.total_latency_ms,
                    "grounded_ratio": ms_resp.citation_verification.grounded_ratio,
                    "facts_hit": ms_hits,
                    "facts_total": ms_total,
                    "fact_coverage": round(ms_hits / max(1, ms_total), 4),
                    "matched_facts": ms_matched,
                    "answer": ms_resp.answer,
                },
                "qualitative_notes": notes,
            }
        )

    comp_md_path = outputs_dir / "multistep_comparison.md"
    _write_comparison_markdown(comparisons, comp_md_path)
    print(f"Saved: {ref_json_path}, {ref_md_path}, {comp_md_path}, and {len(sample_trace_paths)} sample traces.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
