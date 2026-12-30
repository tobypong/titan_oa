"""Single-command CLI entry point for the Banking Research Agent."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from research_agent.config import Config, load_config, sanitize_secrets
from research_agent.llm.base import LLMError
from research_agent.llm.factory import create_llm_provider, resolve_provider_name
from research_agent.orchestrator import ResearchAgent
from research_agent.tools.arxiv import ArxivTool
from research_agent.tools.fred import FredTool
from research_agent.tools.openalex import OpenAlexTool
from research_agent.tools.registry import ToolRegistry
from research_agent.tools.reliability import ReliableToolExecutor
from research_agent.tools.wikipedia import WikipediaTool
from research_agent.tracing import TraceStore


def _configure_stdio_utf8() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def build_default_registry(config: Config) -> ToolRegistry:
    """Register the default domain tools (wikipedia, arxiv, openalex, fred)."""
    registry = ToolRegistry()
    registry.register(WikipediaTool(timeout_s=config.http_timeout_s))
    registry.register(ArxivTool(timeout_s=min(config.http_timeout_s, 10.0)))
    registry.register(OpenAlexTool(timeout_s=min(config.http_timeout_s, 15.0)))
    registry.register(
        FredTool(
            fred_api_key=config.fred_api_key,
            timeout_s=config.http_timeout_s,
        )
    )
    return registry


def _apply_model_override(config: Config, model_name: str) -> None:
    resolved = resolve_provider_name(config)
    if resolved == "gemini":
        config.gemini_model = model_name
    elif resolved == "groq":
        config.groq_model = model_name
    elif resolved == "ollama":
        config.ollama_model = model_name


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent.py",
        description="Banking Startup Multi-Tool Research Agent",
    )
    parser.add_argument(
        "query",
        nargs="?",
        help="Research question to investigate (banking, finance, economics, academic ML/finance)",
    )
    parser.add_argument(
        "--mode",
        choices=["multi-step", "single-pass"],
        default="multi-step",
        help="Orchestration mode (default: multi-step)",
    )
    parser.add_argument(
        "--provider",
        choices=["auto", "gemini", "groq", "ollama"],
        default=None,
        help="Override LLM provider",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Override model name for the resolved LLM provider",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=None,
        help="Maximum planning steps in multi-step mode (default from config: 10)",
    )
    parser.add_argument(
        "--confidence-threshold",
        type=float,
        default=None,
        help="Minimum planner confidence (0.0-1.0) required before synthesizing in multi-step mode (default from config: 0.80)",
    )
    parser.add_argument(
        "--verify",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Run post-synthesis claim-level GroundingVerifier audit (default: enabled; use --no-verify to skip)",
    )
    parser.add_argument(
        "--auto-revise",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Automatically run a single revision pass if GroundingVerifier flags unsupported claims (default: enabled; use --no-auto-revise to audit only)",
    )
    parser.add_argument(
        "--traces-dir",
        default=None,
        help="Directory for SQLite/JSON trace storage (default from config: traces)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print detailed step traces, tool calls, and citation verification info",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON output",
    )
    parser.add_argument(
        "--list-traces",
        action="store_true",
        help="List recent stored run traces",
    )
    parser.add_argument(
        "--show-trace",
        metavar="RUN_ID",
        default=None,
        help="Display a stored run trace by exact run_id or unique prefix",
    )
    parser.add_argument(
        "--list-tools",
        action="store_true",
        help="List registered tools and exit",
    )
    return parser


def _print_tools(registry: ToolRegistry, *, json_output: bool) -> int:
    tools = registry.list_tools()
    if json_output:
        payload = [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": tool.input_schema,
            }
            for tool in tools
        ]
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    print(f"Registered tools ({len(tools)}):")
    for tool in tools:
        print(tool.describe_for_prompt())
    return 0


def _print_traces(store: TraceStore, *, json_output: bool) -> int:
    traces = store.list_traces(limit=20)
    if json_output:
        print(json.dumps(traces, indent=2, ensure_ascii=False))
        return 0

    if not traces:
        print(f"No traces found in {store.traces_dir}.")
        return 0

    print(f"Recent traces in {store.traces_dir} ({len(traces)}):")
    for item in traces:
        q_preview = str(item.get("query") or "")
        if len(q_preview) > 60:
            q_preview = q_preview[:57] + "..."
        print(
            f"- {item['run_id']} | {item['created_at']} | {item['mode']} | "
            f"{item['status']} | grounded={item['grounded_ratio']} | {q_preview}"
        )
    return 0


def _print_single_trace(store: TraceStore, run_id: str, *, json_output: bool) -> int:
    trace = store.get_trace(run_id)
    if trace is None:
        print(
            f"Error: No unique trace found matching '{run_id}' in {store.traces_dir}.",
            file=sys.stderr,
        )
        return 1

    if json_output:
        print(json.dumps(trace, indent=2, ensure_ascii=False))
        return 0

    print(f"Run ID: {trace.get('run_id')}")
    print(f"Query: {trace.get('query')}")
    print(f"Mode: {trace.get('mode')} | Status: {trace.get('status')}")
    print(
        f"Provider/Model: {trace.get('provider')}/{trace.get('model')} | "
        f"Latency: {trace.get('total_latency_ms')} ms"
    )
    steps = trace.get("steps") or []
    print(f"Steps ({len(steps)}):")
    for st in steps:
        tc = st.get("tool_call") or {}
        tr = st.get("tool_result") or {}
        tool_info = ""
        if tc:
            tool_info = f" -> {tc.get('tool_name')}({tc.get('arguments')})"
        if tr:
            status_word = "ok" if tr.get("success") else f"err:{tr.get('error_type')}"
            fb = f" [fallback_from={tr.get('fallback_from')}]" if tr.get("fallback_used") else ""
            tool_info += f" [{status_word}{fb}, retries={tr.get('retries', 0)}]"
        print(f"  step {st.get('step_index')} [{st.get('decision')}]{tool_info}")
    cv = trace.get("citation_verification")
    if isinstance(cv, dict):
        print(
            f"Citations: total={cv.get('total_citations')}, "
            f"valid={cv.get('valid_citations')}, "
            f"invalid={cv.get('invalid_citations')}, "
            f"grounded_ratio={cv.get('grounded_ratio')}"
        )
        if cv.get("warnings"):
            print(f"Warnings: {cv.get('warnings')}")
    if trace.get("final_answer"):
        print("\n" + str(trace["final_answer"]))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run the research agent CLI and return a process exit code."""
    _configure_stdio_utf8()
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1

    try:
        config = load_config()
        if args.traces_dir is not None:
            config.traces_dir = args.traces_dir
        if args.max_steps is not None:
            if args.max_steps < 1:
                raise ValueError(f"--max-steps must be >= 1, got {args.max_steps}")
            config.max_steps = args.max_steps
        if args.confidence_threshold is not None:
            if not (0.0 <= args.confidence_threshold <= 1.0):
                raise ValueError(
                    f"--confidence-threshold must be between 0.0 and 1.0, got {args.confidence_threshold}"
                )
            config.confidence_threshold = args.confidence_threshold
        if args.provider is not None:
            config.llm_provider = args.provider
        if args.model is not None:
            _apply_model_override(config, args.model.strip())
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1

    registry = build_default_registry(config)

    if args.list_tools:
        return _print_tools(registry, json_output=args.json_output)

    if args.list_traces:
        store = TraceStore(config.traces_dir)
        return _print_traces(store, json_output=args.json_output)

    if args.show_trace is not None:
        store = TraceStore(config.traces_dir)
        return _print_single_trace(store, args.show_trace, json_output=args.json_output)

    if not args.query or not args.query.strip():
        print(
            "Error: A research query is required unless using --list-tools, --list-traces, or --show-trace.",
            file=sys.stderr,
        )
        return 1

    secrets = (config.gemini_api_key, config.groq_api_key, config.fred_api_key)

    try:
        llm_provider = create_llm_provider(config)
    except LLMError as exc:
        print(f"LLM configuration error: {sanitize_secrets(str(exc), secrets)}", file=sys.stderr)
        return 1

    executor = ReliableToolExecutor(registry)
    trace_store = TraceStore(config.traces_dir)
    agent = ResearchAgent(
        llm_provider=llm_provider,
        tool_registry=registry,
        executor=executor,
        trace_store=trace_store,
        config=config,
    )

    try:
        response = agent.run(
            args.query.strip(),
            mode=args.mode,
            max_steps=args.max_steps,
            confidence_threshold=args.confidence_threshold,
            verify_grounding=args.verify,
            auto_revise=args.auto_revise,
        )
    except (LLMError, ValueError) as exc:
        print(f"Error: {sanitize_secrets(str(exc), secrets)}", file=sys.stderr)
        return 1

    audit = response.trace.metadata.get("grounding_audit")
    revised = bool(response.trace.metadata.get("grounding_revised"))
    audit_err = response.trace.metadata.get("grounding_audit_error")

    if args.json_output:
        payload = response.to_dict()
        if audit is not None:
            payload["grounding_audit"] = audit
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    if args.verbose:
        print(
            f"[run_id={response.run_id}] mode={response.mode} "
            f"provider={response.trace.provider}/{response.trace.model} "
            f"status={response.trace.status} latency={response.trace.total_latency_ms}ms"
        )
        for st in response.trace.steps:
            tc_str = (
                f"{st.tool_call.tool_name}({st.tool_call.arguments})"
                if st.tool_call is not None
                else "-"
            )
            tr_str = ""
            if st.tool_result is not None:
                tr_str = (
                    f" -> success={st.tool_result.success} "
                    f"retries={st.tool_result.retries} "
                    f"fallback={st.tool_result.fallback_used}"
                )
            print(f"  step {st.step_index} [{st.decision}]: {tc_str}{tr_str}")
        if isinstance(audit, dict):
            print(
                f"[Grounding Audit] passed={audit.get('passed')} | claims={audit.get('total_claims')} | "
                f"supported={audit.get('supported_claims')} | unsupported={audit.get('unsupported_claims')} | "
                f"support_ratio={audit.get('support_ratio')} | revised={revised}"
            )
        elif audit_err:
            print(f"[Grounding Audit] warning: skipped due to error: {audit_err}")
        print()

    audit_suffix = ""
    if isinstance(audit, dict):
        if audit.get("passed"):
            rev_note = " (revised)" if revised else ""
            audit_suffix = (
                f" | Audit: PASS ({audit.get('supported_claims')}/{audit.get('total_claims')}){rev_note}"
            )
        else:
            audit_suffix = (
                f" | Audit: FAIL ({audit.get('unsupported_claims')} unsupported)"
            )
    elif audit_err:
        audit_suffix = " | Audit: ERROR"

    print(response.answer)
    print(
        f"\n---\nRun ID: {response.run_id} | Mode: {response.mode} | "
        f"Status: {response.trace.status} | Grounded: {response.citation_verification.grounded_ratio}"
        f"{audit_suffix} | Latency: {response.trace.total_latency_ms} ms"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
