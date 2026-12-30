"""Controlled live-tool + live-LLM fault-injection experiments (Normal vs. Degraded)."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import time
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from research_agent.config import Config, load_config, sanitize_secrets
from research_agent.llm.base import LLMError, LLMProvider
from research_agent.llm.factory import create_llm_provider
from research_agent.models import AgentResponse
from research_agent.orchestrator import ResearchAgent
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

ARXIV_QUERY = "Search arXiv for recent academic research on using machine learning for credit risk assessment."
ARXIV_FACTS: list[list[str]] = [
    ["credit risk"],
    ["machine learning", "deep learning", "neural", "gradient", "ensemble"],
    ["arxiv", "openalex", "doi", "paper", "study", "research", "model"],
]

FRED_QUERY = "What is the current US unemployment rate and how has it changed over the past year?"
FRED_FACTS: list[list[str]] = [
    ["unrate", "unemployment rate"],
    ["%", "percent"],
    ["year", "1y", "12-month", "prior", "change"],
]


def _configure_stdio_utf8() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _build_registry(config: Config, fault_injector: FaultInjector | None = None) -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(WikipediaTool(timeout_s=config.http_timeout_s))
    registry.register(ArxivTool(timeout_s=min(config.http_timeout_s, 10.0)))
    registry.register(
        OpenAlexTool(
            timeout_s=min(config.http_timeout_s, 15.0),
            fault_injector=fault_injector,
        )
    )
    registry.register(
        FredTool(
            fred_api_key=config.fred_api_key,
            fault_injector=fault_injector,
            timeout_s=config.http_timeout_s,
        )
    )
    return registry


def _fact_coverage(answer: str, fact_groups: list[list[str]]) -> float:
    lower = (answer or "").lower()
    hits = sum(1 for group in fact_groups if any(term.lower() in lower for term in group))
    return round(hits / max(1, len(fact_groups)), 4)


def _extract_run_telemetry(
    response: AgentResponse,
    target_tool: str,
    cb: CircuitBreaker,
    all_cbs: dict[str, CircuitBreaker] | None = None,
) -> dict[str, Any]:
    tools_requested: list[str] = []
    tools_used: list[str] = []
    fallback_chains: list[str] = []
    internal_fallback_chains: list[list[str]] = []
    retries_total = 0
    target_retries = 0
    fallback_used = False
    fallback_froms: list[str] = []
    fallback_attempts: list[dict[str, Any]] = []
    fred_latest_value: Any = None
    fred_latest_date: Any = None
    fred_yoy_abs: Any = None

    for st in response.trace.steps:
        if st.decision != "call_tool" or st.tool_result is None:
            continue
        if st.tool_call and st.tool_call.tool_name and st.tool_call.tool_name not in tools_requested:
            tools_requested.append(st.tool_call.tool_name)
        tr = st.tool_result
        if tr.tool_name and tr.tool_name not in tools_used:
            tools_used.append(tr.tool_name)
        retries_total += tr.retries
        if st.tool_call and st.tool_call.tool_name == target_tool:
            target_retries += tr.retries
        if tr.fallback_used:
            fallback_used = True
            if tr.fallback_from and tr.fallback_from not in fallback_froms:
                fallback_froms.append(tr.fallback_from)
            chain_entry = f"{tr.fallback_from}->{tr.tool_name}"
            if chain_entry not in fallback_chains:
                fallback_chains.append(chain_entry)
        if isinstance(tr.raw_payload, dict):
            if isinstance(tr.raw_payload.get("fallback_attempts"), list):
                for att in tr.raw_payload["fallback_attempts"]:
                    if isinstance(att, dict):
                        fallback_attempts.append(att)
            if "fallback_chain" in tr.raw_payload:
                chain = tr.raw_payload["fallback_chain"]
                if isinstance(chain, list):
                    internal_fallback_chains.append([str(x) for x in chain])
            if "latest_value" in tr.raw_payload:
                fred_latest_value = tr.raw_payload.get("latest_value")
                fred_latest_date = tr.raw_payload.get("latest_date")
                fred_yoy_abs = tr.raw_payload.get("yoy_abs_change")

    cb_states = {str(name): breaker.state for name, breaker in (all_cbs or {}).items()}
    if target_tool not in cb_states:
        cb_states[target_tool] = cb.state

    return {
        "run_id": response.run_id,
        "status": response.trace.status,
        "tools_requested": tools_requested,
        "tools_used": tools_used,
        "evidence_count": len(response.evidence),
        "grounded_ratio": response.citation_verification.grounded_ratio,
        "total_citations": response.citation_verification.total_citations,
        "invalid_citations": response.citation_verification.invalid_citations,
        "total_latency_ms": response.trace.total_latency_ms,
        "retries_total": retries_total,
        "target_tool_retries": target_retries,
        "fallback_used": fallback_used,
        "fallback_from": fallback_froms[0] if fallback_froms else None,
        "fallback_froms": fallback_froms,
        "fallback_chains": fallback_chains,
        "fallback_attempts": fallback_attempts,
        "internal_fallback_chains": internal_fallback_chains,
        "circuit_breaker_final_state": cb.state,
        "circuit_breaker_states": cb_states,
        "fred_latest_date": fred_latest_date,
        "fred_latest_value": fred_latest_value,
        "fred_yoy_abs_change": fred_yoy_abs,
    }


def _run_agent_once(
    config: Config,
    llm_provider: LLMProvider,
    trace_store: TraceStore,
    query: str,
    target_tool: str,
    fact_groups: list[list[str]],
    *,
    fault_injector: FaultInjector | None = None,
    retry_policy: RetryPolicy | None = None,
    circuit_breakers: dict[str, CircuitBreaker] | None = None,
) -> tuple[AgentResponse, dict[str, Any]]:
    registry = _build_registry(config, fault_injector=fault_injector)
    cb_map = circuit_breakers if circuit_breakers is not None else {target_tool: CircuitBreaker()}
    executor = ReliableToolExecutor(
        registry=registry,
        retry_policy=retry_policy or RetryPolicy(max_retries=3, base_delay_s=0.2, max_delay_s=1.0, jitter=0.1),
        circuit_breakers=cb_map,
        fault_injector=fault_injector,
    )
    agent = ResearchAgent(
        llm_provider=llm_provider,
        tool_registry=registry,
        executor=executor,
        trace_store=trace_store,
        config=config,
    )
    resp: AgentResponse | None = None
    for attempt in range(3):
        try:
            resp = agent.run(query, mode="multi-step")
            break
        except LLMError as llm_exc:
            if llm_exc.error_type in {"http_5xx", "http_429", "timeout", "network_error"} and attempt < 2:
                wait_s = 10.0 * (attempt + 1)
                print(f"  [transient LLM {llm_exc.error_type}, retrying in {wait_s:.0f}s...]")
                time.sleep(wait_s)
                continue
            raise
    assert resp is not None
    all_cbs = {tool.name: executor.get_circuit_breaker(tool.name) for tool in registry.list_tools()}
    telemetry = _extract_run_telemetry(
        resp,
        target_tool,
        executor.get_circuit_breaker(target_tool),
        all_cbs=all_cbs,
    )
    telemetry["fact_coverage"] = _fact_coverage(resp.answer, fact_groups)
    return resp, telemetry


def _build_delta(normal: dict[str, Any], degraded: dict[str, Any]) -> dict[str, Any]:
    return {
        "fact_coverage_delta": round(degraded["fact_coverage"] - normal["fact_coverage"], 4),
        "grounded_ratio_delta": round(degraded["grounded_ratio"] - normal["grounded_ratio"], 4),
        "latency_delta_ms": round(degraded["total_latency_ms"] - normal["total_latency_ms"], 2),
        "evidence_count_delta": degraded["evidence_count"] - normal["evidence_count"],
    }


def _write_markdown_report(
    provider: str,
    model: str,
    scenarios: list[dict[str, Any]],
    out_path: Path,
) -> None:
    lines: list[str] = [
        "# Fault-Injection & Resilience Evaluation Report",
        "",
        f"- **Provider / Model:** `{provider}/{model}`",
        f"- **Scenarios Tested:** `{len(scenarios)}` (all executed against live LLM + live tools)",
        "",
        "## Normal vs. Degraded Summary Table",
        "",
        "| Scenario | Target | Condition | Normal Facts / Grounded | Degraded Facts / Grounded | Fact Delta | Latency Delta (ms) | Retries | Fallback Chain | CB Final State | Checks |",
        "|---|---|---|---:|---:|---:|---:|---:|---|---|---|",
    ]

    for sc in scenarios:
        n = sc["normal"]
        d = sc["degraded"]
        delta = sc["delta"]
        if d["fallback_chains"]:
            fb_str = ", ".join(d["fallback_chains"])
        elif d["internal_fallback_chains"]:
            fb_str = " -> ".join(d["internal_fallback_chains"][0])
        else:
            fb_str = "(none)"
        checks_ok = "PASS" if sc["all_checks_passed"] else "FAIL"
        lines.append(
            f"| {sc['id']}: {sc['name']} | `{sc['target_tool']}` | `{sc['fault_description']}` | "
            f"{n['fact_coverage']:.0%} / {n['grounded_ratio']:.2f} | "
            f"{d['fact_coverage']:.0%} / {d['grounded_ratio']:.2f} | "
            f"{delta['fact_coverage_delta']:+.2f} | {delta['latency_delta_ms']:+.1f} | "
            f"{d['target_tool_retries']} | `{fb_str}` | `{d['circuit_breaker_final_state']}` | **{checks_ok}** |"
        )

    lines.extend(["", "## Scenario Details", ""])
    for sc in scenarios:
        n = sc["normal"]
        d = sc["degraded"]
        delta = sc["delta"]
        lines.extend(
            [
                f"### {sc['id']}: {sc['name']}",
                "",
                f"- **Query:** {sc['query']}",
                f"- **Injected Fault:** `{sc['fault_description']}`",
                f"- **Normal Run (`{n['run_id']}`):** status=`{n['status']}`, requested=`{n['tools_requested']}`, tools=`{n['tools_used']}`, "
                f"evidence=`{n['evidence_count']}`, facts=`{n['fact_coverage']:.0%}`, "
                f"grounded=`{n['grounded_ratio']:.2f}`, latency=`{n['total_latency_ms']:.1f} ms`, "
                f"cb=`{n['circuit_breaker_final_state']}`",
                f"- **Degraded Run (`{d['run_id']}`):** status=`{d['status']}`, requested=`{d['tools_requested']}`, tools=`{d['tools_used']}`, "
                f"evidence=`{d['evidence_count']}`, facts=`{d['fact_coverage']:.0%}`, "
                f"grounded=`{d['grounded_ratio']:.2f}`, latency=`{d['total_latency_ms']:.1f} ms`, "
                f"retries=`{d['target_tool_retries']}`, fallback_used=`{d['fallback_used']}`, "
                f"fallback_from=`{d['fallback_from']}`, internal_chains=`{d['internal_fallback_chains']}`, "
                f"cb=`{d['circuit_breaker_final_state']}`",
                f"- **Quality Delta:** fact_coverage=`{delta['fact_coverage_delta']:+.4f}`, "
                f"grounded_ratio=`{delta['grounded_ratio_delta']:+.4f}`, "
                f"latency=`{delta['latency_delta_ms']:+.1f} ms`",
                "- **Verification Checks:**",
            ]
        )
        for check_name, passed in sc["checks"].items():
            lines.append(f"  - `{check_name}`: **{'PASS' if passed else 'FAIL'}**")
        lines.append("")

    out_path.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    _configure_stdio_utf8()
    config = load_config()
    llm_provider = create_llm_provider(config)
    trace_store = TraceStore(config.traces_dir)
    secrets = (config.gemini_api_key, config.groq_api_key, config.fred_api_key)

    print(
        f"Running live fault-injection suite "
        f"(provider={llm_provider.provider_name}, model={llm_provider.model_name})..."
    )

    try:
        # Normal baseline 1: FRED unemployment (used for Scenarios A, C, D)
        print("[Baseline 1/2] Normal run for FRED unemployment query...")
        _, fred_normal = _run_agent_once(
            config,
            llm_provider,
            trace_store,
            FRED_QUERY,
            target_tool="fred",
            fact_groups=FRED_FACTS,
        )
        print(
            f"  -> run_id={fred_normal['run_id']} tools={fred_normal['tools_used']} "
            f"latest={fred_normal['fred_latest_value']} ({fred_normal['fred_latest_date']}) "
            f"facts={fred_normal['fact_coverage']:.0%} grounded={fred_normal['grounded_ratio']:.2f}"
        )

        # Scenario A: Transient 503 x2 on fred -> RetryPolicy recovers with retries=2
        time.sleep(2.0)
        print("[Scenario A] Transient http_503 x2 on fred...")
        inj_a = FaultInjector()
        inj_a.inject_fault("fred", "http_503", count=2)
        _, fred_transient = _run_agent_once(
            config,
            llm_provider,
            trace_store,
            FRED_QUERY,
            target_tool="fred",
            fact_groups=FRED_FACTS,
            fault_injector=inj_a,
            retry_policy=RetryPolicy(max_retries=3, base_delay_s=0.15, max_delay_s=0.6, jitter=0.05),
            circuit_breakers={"fred": CircuitBreaker(failure_threshold=3, recovery_timeout_s=30.0)},
        )
        checks_a = {
            "retries_eq_2": fred_transient["target_tool_retries"] == 2,
            "recovered_without_fallback": (
                not fred_transient["fallback_used"] and "fred" in fred_transient["tools_used"]
            ),
            "circuit_remains_closed": fred_transient["circuit_breaker_final_state"] == "CLOSED",
            "zero_fact_loss": fred_transient["fact_coverage"] >= fred_normal["fact_coverage"],
            "grounded_ok": fred_transient["grounded_ratio"] >= 0.9,
        }
        print(
            f"  -> run_id={fred_transient['run_id']} retries={fred_transient['target_tool_retries']} "
            f"fallback={fred_transient['fallback_used']} cb={fred_transient['circuit_breaker_final_state']} "
            f"checks={checks_a}"
        )

        # Normal baseline 2: arXiv credit risk (used for Scenario B)
        time.sleep(2.0)
        print("[Baseline 2/2] Normal run for arXiv credit risk query...")
        _, arxiv_normal = _run_agent_once(
            config,
            llm_provider,
            trace_store,
            ARXIV_QUERY,
            target_tool="arxiv",
            fact_groups=ARXIV_FACTS,
        )
        print(
            f"  -> run_id={arxiv_normal['run_id']} requested={arxiv_normal['tools_requested']} "
            f"tools={arxiv_normal['tools_used']} facts={arxiv_normal['fact_coverage']:.0%} "
            f"grounded={arxiv_normal['grounded_ratio']:.2f}"
        )

        # Scenario B: Persistent http_503 on arxiv -> retries, CircuitBreaker OPEN, fallback arxiv -> openalex
        time.sleep(2.0)
        print("[Scenario B] Persistent http_503 on arxiv -> CircuitBreaker OPEN + openalex fallback...")
        inj_b = FaultInjector()
        inj_b.inject_fault("arxiv", "http_503", count=None)
        _, arxiv_persistent = _run_agent_once(
            config,
            llm_provider,
            trace_store,
            ARXIV_QUERY,
            target_tool="arxiv",
            fact_groups=ARXIV_FACTS,
            fault_injector=inj_b,
            retry_policy=RetryPolicy(max_retries=2, base_delay_s=0.15, max_delay_s=0.5, jitter=0.0),
            circuit_breakers={"arxiv": CircuitBreaker(failure_threshold=1, recovery_timeout_s=60.0)},
        )
        checks_b = {
            "retried_before_trip": arxiv_persistent["target_tool_retries"] >= 2,
            "circuit_opened": arxiv_persistent["circuit_breaker_final_state"] == "OPEN",
            "fallback_used_true": arxiv_persistent["fallback_used"] is True,
            "fallback_from_arxiv": arxiv_persistent["fallback_from"] == "arxiv",
            "openalex_evidence_returned": "openalex" in arxiv_persistent["tools_used"],
            "grounded_ok": arxiv_persistent["grounded_ratio"] >= 0.9,
        }
        print(
            f"  -> run_id={arxiv_persistent['run_id']} retries={arxiv_persistent['target_tool_retries']} "
            f"fallback={arxiv_persistent['fallback_used']} from={arxiv_persistent['fallback_from']} "
            f"tools={arxiv_persistent['tools_used']} cb={arxiv_persistent['circuit_breaker_final_state']} checks={checks_b}"
        )

        # Scenario C: fred_api fault -> internal fred_api -> fred_csv fallback
        time.sleep(2.0)
        print("[Scenario C] fred_api fault -> internal fred_api -> fred_csv fallback...")
        inj_c = FaultInjector()
        inj_c.inject_fault("fred_api", "http_503", count=None)
        _, fred_api_fault = _run_agent_once(
            config,
            llm_provider,
            trace_store,
            FRED_QUERY,
            target_tool="fred",
            fact_groups=FRED_FACTS,
            fault_injector=inj_c,
            retry_policy=RetryPolicy(max_retries=2, base_delay_s=0.15, max_delay_s=0.5, jitter=0.0),
            circuit_breakers={"fred": CircuitBreaker(failure_threshold=3, recovery_timeout_s=30.0)},
        )
        internal_chains = fred_api_fault["internal_fallback_chains"]
        has_api_to_csv = any(chain == ["fred_api", "fred_csv"] for chain in internal_chains)
        exact_data_match = (
            fred_api_fault["fred_latest_value"] is not None
            and fred_api_fault["fred_latest_value"] == fred_normal["fred_latest_value"]
            and fred_api_fault["fred_yoy_abs_change"] == fred_normal["fred_yoy_abs_change"]
        )
        checks_c = {
            "internal_fred_api_to_csv_chain": has_api_to_csv if config.fred_api_key else True,
            "exact_fred_data_preserved": exact_data_match,
            "zero_fact_loss": fred_api_fault["fact_coverage"] >= fred_normal["fact_coverage"],
            "circuit_remains_closed": fred_api_fault["circuit_breaker_final_state"] == "CLOSED",
            "grounded_ok": fred_api_fault["grounded_ratio"] >= 0.9,
        }
        print(
            f"  -> run_id={fred_api_fault['run_id']} chains={internal_chains} "
            f"latest={fred_api_fault['fred_latest_value']} exact_match={exact_data_match} checks={checks_c}"
        )

        # Scenario D: Persistent http_503 on fred -> CircuitBreaker OPEN + wikipedia fallback
        time.sleep(2.0)
        print("[Scenario D] Persistent http_503 on fred -> CircuitBreaker OPEN + wikipedia fallback...")
        inj_d = FaultInjector()
        inj_d.inject_fault("fred", "http_503", count=None)
        _, fred_persistent = _run_agent_once(
            config,
            llm_provider,
            trace_store,
            FRED_QUERY,
            target_tool="fred",
            fact_groups=FRED_FACTS,
            fault_injector=inj_d,
            retry_policy=RetryPolicy(max_retries=2, base_delay_s=0.15, max_delay_s=0.5, jitter=0.0),
            circuit_breakers={"fred": CircuitBreaker(failure_threshold=1, recovery_timeout_s=60.0)},
        )
        checks_d = {
            "retried_before_trip": fred_persistent["target_tool_retries"] >= 2,
            "circuit_opened": fred_persistent["circuit_breaker_final_state"] == "OPEN",
            "fallback_used_true": fred_persistent["fallback_used"] is True,
            "fallback_from_fred": fred_persistent["fallback_from"] == "fred",
            "wikipedia_evidence_returned": "wikipedia" in fred_persistent["tools_used"],
            "grounded_ok": fred_persistent["grounded_ratio"] >= 0.9,
        }
        print(
            f"  -> run_id={fred_persistent['run_id']} retries={fred_persistent['target_tool_retries']} "
            f"fallback={fred_persistent['fallback_used']} from={fred_persistent['fallback_from']} "
            f"cb={fred_persistent['circuit_breaker_final_state']} checks={checks_d}"
        )

        # Scenario E: Persistent http_503 on BOTH arxiv and openalex -> cascades arxiv -> openalex(fail) -> wikipedia
        time.sleep(2.0)
        print("[Scenario E] Persistent http_503 on arxiv + openalex -> cascade to wikipedia fallback...")
        inj_e = FaultInjector()
        inj_e.inject_fault("arxiv", "http_503", count=None)
        inj_e.inject_fault("openalex", "http_503", count=None)
        _, arxiv_double_fault = _run_agent_once(
            config,
            llm_provider,
            trace_store,
            ARXIV_QUERY,
            target_tool="arxiv",
            fact_groups=ARXIV_FACTS,
            fault_injector=inj_e,
            retry_policy=RetryPolicy(max_retries=2, base_delay_s=0.15, max_delay_s=0.5, jitter=0.0),
            circuit_breakers={
                "arxiv": CircuitBreaker(failure_threshold=1, recovery_timeout_s=60.0),
                "openalex": CircuitBreaker(failure_threshold=1, recovery_timeout_s=60.0),
            },
        )
        checks_e = {
            "retried_before_trip": arxiv_double_fault["target_tool_retries"] >= 2,
            "arxiv_circuit_opened": arxiv_double_fault["circuit_breaker_final_state"] == "OPEN",
            "openalex_circuit_opened": (
                arxiv_double_fault["circuit_breaker_states"].get("openalex") == "OPEN"
            ),
            "fallback_used_true": arxiv_double_fault["fallback_used"] is True,
            "fallback_from_arxiv": "arxiv->wikipedia" in arxiv_double_fault["fallback_chains"],
            "openalex_attempted_in_cascade": any(
                att.get("tool_name") == "openalex" for att in arxiv_double_fault["fallback_attempts"]
            ),
            "wikipedia_evidence_returned": "wikipedia" in arxiv_double_fault["tools_used"],
            "grounded_ok": arxiv_double_fault["grounded_ratio"] >= 0.9,
        }
        print(
            f"  -> run_id={arxiv_double_fault['run_id']} retries={arxiv_double_fault['target_tool_retries']} "
            f"fallback={arxiv_double_fault['fallback_used']} from={arxiv_double_fault['fallback_from']} "
            f"tools={arxiv_double_fault['tools_used']} cbs={arxiv_double_fault['circuit_breaker_states']} "
            f"checks={checks_e}"
        )

    except Exception as exc:
        print(f"ERROR in fault injection run: {sanitize_secrets(str(exc), secrets)}", file=sys.stderr)
        raise

    scenarios = [
        {
            "id": "Scenario A",
            "name": "Transient http_503 x2 on fred (Retry Recovery)",
            "target_tool": "fred",
            "query": FRED_QUERY,
            "fault_description": "fred: http_503 (count=2)",
            "normal": fred_normal,
            "degraded": fred_transient,
            "delta": _build_delta(fred_normal, fred_transient),
            "checks": checks_a,
            "all_checks_passed": all(checks_a.values()),
        },
        {
            "id": "Scenario B",
            "name": "Persistent http_503 on arxiv (CircuitBreaker OPEN + OpenAlex Fallback)",
            "target_tool": "arxiv",
            "query": ARXIV_QUERY,
            "fault_description": "arxiv: http_503 (persistent, threshold=1)",
            "normal": arxiv_normal,
            "degraded": arxiv_persistent,
            "delta": _build_delta(arxiv_normal, arxiv_persistent),
            "checks": checks_b,
            "all_checks_passed": all(checks_b.values()),
        },
        {
            "id": "Scenario C",
            "name": "fred_api fault (Internal fred_api -> fred_csv Fallback)",
            "target_tool": "fred",
            "query": FRED_QUERY,
            "fault_description": "fred_api: http_503 (persistent)",
            "normal": fred_normal,
            "degraded": fred_api_fault,
            "delta": _build_delta(fred_normal, fred_api_fault),
            "checks": checks_c,
            "all_checks_passed": all(checks_c.values()),
        },
        {
            "id": "Scenario D",
            "name": "Persistent http_503 on fred (CircuitBreaker OPEN + Fallback)",
            "target_tool": "fred",
            "query": FRED_QUERY,
            "fault_description": "fred: http_503 (persistent, threshold=1)",
            "normal": fred_normal,
            "degraded": fred_persistent,
            "delta": _build_delta(fred_normal, fred_persistent),
            "checks": checks_d,
            "all_checks_passed": all(checks_d.values()),
        },
        {
            "id": "Scenario E",
            "name": "Persistent http_503 on arxiv + openalex (Cascade to Wikipedia Fallback)",
            "target_tool": "arxiv",
            "query": ARXIV_QUERY,
            "fault_description": "arxiv + openalex: http_503 (persistent, threshold=1)",
            "normal": arxiv_normal,
            "degraded": arxiv_double_fault,
            "delta": _build_delta(arxiv_normal, arxiv_double_fault),
            "checks": checks_e,
            "all_checks_passed": all(checks_e.values()),
        },
    ]

    outputs_dir = ROOT_DIR / "outputs"
    outputs_dir.mkdir(parents=True, exist_ok=True)
    json_path = outputs_dir / "fault_injection_report.json"
    md_path = outputs_dir / "fault_injection_report.md"

    json_path.write_text(
        json.dumps(
            {
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "provider": llm_provider.provider_name,
                "model": llm_provider.model_name,
                "all_scenarios_passed": all(sc["all_checks_passed"] for sc in scenarios),
                "scenarios": scenarios,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    _write_markdown_report(llm_provider.provider_name, llm_provider.model_name, scenarios, md_path)

    print(f"\nSaved: {json_path} and {md_path}")
    print(f"All scenarios passed: {all(sc['all_checks_passed'] for sc in scenarios)}")
    return 0 if all(sc["all_checks_passed"] for sc in scenarios) else 1


if __name__ == "__main__":
    raise SystemExit(main())
