"""Structured ReAct research orchestrator and deterministic citation verifier."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import re
import time
from typing import Any
import uuid

from research_agent.config import Config, sanitize_secrets
from research_agent.llm.base import LLMError, LLMProvider
from research_agent.models import (
    AgentResponse,
    CitationVerification,
    EvidenceItem,
    RunTrace,
    StepTrace,
    ToolCallRequest,
    ToolResult,
)
from research_agent.tools.registry import ToolRegistry
from research_agent.tools.reliability import ReliableToolExecutor
from research_agent.tracing import TraceStore

_CITATION_GROUP_RE = re.compile(r"\[(\d{1,2}(?:\s*,\s*\d{1,2})*)\](?!\()")
_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_SOURCES_HEADING_RE = re.compile(r"(?im)^##\s+Sources\s*$")
_NEXT_H2_RE = re.compile(r"(?m)^##\s+")
_SOURCE_ENTRY_START_RE = re.compile(r"^\s*(?:[-*]\s+)?\[\d{1,2}\](?!\()(?:\s|$)")
_SOURCE_ENTRY_SPLIT_RE = re.compile(r"(?:^|(?<=\s))(?:[-*]\s+)?(?=\[\d{1,2}\](?!\()(?:\s|$))")
_VALID_MODES = frozenset({"multi-step", "single-pass"})
_VALID_ACTIONS = frozenset({"call_tool", "synthesize", "refuse"})

PLANNER_SCHEMA_HINT = """{
  "action": "call_tool" | "synthesize" | "refuse",
  "reasoning": "Brief rationale for this decision",
  "tool_name": "wikipedia" | "arxiv" | "openalex" | "fred" | null,
  "tool_args": {} | null,
  "refusal_reason": "string | null"
}"""


def _safe_int(val: Any) -> int | None:
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _normalize_url(url: str) -> str:
    cleaned = url.rstrip(".,;:!?\"']")
    while cleaned.endswith(")") and cleaned.count(")") > cleaned.count("("):
        cleaned = cleaned[:-1].rstrip(".,;:!?\"']")
    return cleaned.rstrip("/")


def _evidence_dedup_key(item: EvidenceItem) -> tuple[str, ...]:
    url = (item.url or "").strip()
    if url:
        return ("url", _normalize_url(url))
    identifier = (item.identifier or "").strip()
    source_type = (item.source_type or "").strip().lower()
    if identifier:
        return ("id", source_type, identifier.lower())
    title = " ".join((item.title or "").lower().split())
    return ("title", source_type, title)


def _normalize_sources_markdown(answer: str) -> str:
    """Ensure [n] entries under ## Sources are formatted as individual '- [n] ...' lines."""
    if not answer:
        return answer
    heading_match = _SOURCES_HEADING_RE.search(answer)
    if heading_match is None:
        return answer

    body_start = heading_match.end()
    next_heading = _NEXT_H2_RE.search(answer, pos=body_start)
    body_end = next_heading.start() if next_heading is not None else len(answer)

    prefix = answer[:body_start]
    sources_body = answer[body_start:body_end]
    suffix = answer[body_end:]

    normalized_lines: list[str] = []
    for raw_line in sources_body.splitlines():
        stripped = raw_line.strip()
        if _SOURCE_ENTRY_START_RE.match(stripped):
            parts = [p.strip() for p in _SOURCE_ENTRY_SPLIT_RE.split(stripped) if p.strip()]
            for part in parts:
                if re.match(r"^\[\d{1,2}\](?!\()", part):
                    normalized_lines.append(f"- {part}")
                else:
                    normalized_lines.append(part)
        else:
            normalized_lines.append(raw_line)

    rebuilt_body = "\n".join(normalized_lines)
    if sources_body.endswith("\n") and not rebuilt_body.endswith("\n"):
        rebuilt_body += "\n"
    return f"{prefix}{rebuilt_body}{suffix}"


def verify_citations(
    answer_text: str,
    evidence_items: list[EvidenceItem],
    out_of_scope: bool = False,
) -> CitationVerification:
    """Verify inline numeric [n] citations and URLs against retrieved EvidenceItems."""
    text = answer_text or ""
    all_refs: list[int] = []
    for match in _CITATION_GROUP_RE.finditer(text):
        group_str = match.group(1)
        for token in group_str.split(","):
            num = _safe_int(token.strip())
            if num is not None:
                all_refs.append(num)

    max_id = len(evidence_items)
    valid_refs = [n for n in all_refs if 1 <= n <= max_id]
    invalid_refs = [n for n in all_refs if n < 1 or n > max_id]

    valid_citations = sorted(set(valid_refs))
    invalid_citations = sorted(set(invalid_refs))
    total_citations = len(all_refs)

    uncited_evidence_ids = [
        item.id
        for item in evidence_items
        if _safe_int(item.id) not in valid_citations
    ]

    known_urls = {_normalize_url(item.url) for item in evidence_items if item.url}
    extracted_urls = [_normalize_url(m.group(0)) for m in _URL_RE.finditer(text)]
    ungrounded_urls = [u for u in extracted_urls if u and u not in known_urls]

    warnings: list[str] = []
    if invalid_citations:
        warnings.append(f"Out-of-range citation(s): {invalid_citations}")
    seen_warn_urls: set[str] = set()
    for bad_url in ungrounded_urls:
        if bad_url not in seen_warn_urls:
            seen_warn_urls.add(bad_url)
            warnings.append(f"Ungrounded URL in answer: {bad_url}")

    if out_of_scope and not all_refs and not ungrounded_urls:
        grounded_ratio = 1.0
    elif not out_of_scope and evidence_items and not all_refs:
        grounded_ratio = 0.0
        warnings.append("No inline citations in answer despite retrieved evidence")
    elif not all_refs and not ungrounded_urls:
        grounded_ratio = 1.0
    else:
        grounded_ratio = round(
            len(valid_refs) / max(1, len(all_refs) + len(ungrounded_urls)),
            4,
        )

    return CitationVerification(
        total_citations=total_citations,
        valid_citations=valid_citations,
        invalid_citations=invalid_citations,
        uncited_evidence_ids=uncited_evidence_ids,
        grounded_ratio=grounded_ratio,
        warnings=warnings,
    )


@dataclass
class AgentState:
    """Mutable per-run execution state for the research orchestrator."""

    query: str
    mode: str
    evidence_store: list[EvidenceItem] = field(default_factory=list)
    seen_calls: dict[tuple[str, str], ToolResult] = field(default_factory=dict)
    steps: list[StepTrace] = field(default_factory=list)
    step_evidence_counts: dict[int, tuple[int, int]] = field(default_factory=dict)


class ResearchAgent:
    """Structured ReAct research orchestrator with deduplication and grounded synthesis."""

    def __init__(
        self,
        llm_provider: LLMProvider,
        tool_registry: ToolRegistry,
        executor: ReliableToolExecutor,
        trace_store: TraceStore | None = None,
        config: Config | None = None,
    ) -> None:
        self.llm_provider = llm_provider
        self.tool_registry = tool_registry
        self.executor = executor
        self.trace_store = trace_store
        self.config = config

    def _config_secrets(self) -> tuple[str | None, ...]:
        if self.config is None:
            return ()
        return (
            self.config.gemini_api_key,
            self.config.groq_api_key,
            self.config.fred_api_key,
        )

    def _get_circuit_state(self, tool_name: str | None) -> str | None:
        if not tool_name:
            return None
        get_cb = getattr(self.executor, "get_circuit_breaker", None)
        if not callable(get_cb):
            return None
        cb = get_cb(tool_name)
        if cb is None:
            return None
        state_val = getattr(cb, "state", None)
        return str(state_val) if state_val else None

    def _build_planner_prompts(
        self,
        state: AgentState,
        step_index: int,
        max_steps: int,
    ) -> tuple[str, str]:
        tools_desc = self.tool_registry.describe_for_prompt()
        if state.mode == "single-pass":
            mode_guidance = (
                "Execution mode is SINGLE-PASS (step 0 only). You may either return a single "
                "'tool_name' + 'tool_args', OR a 'tool_calls' list of up to 3 complementary "
                "tool calls to run in parallel/batch for step 0, OR 'refuse' if out of scope."
            )
        else:
            mode_guidance = (
                f"Execution mode is MULTI-STEP (step {step_index + 1} of {max_steps}). "
                "Choose ONE targeted tool call per step when more evidence is needed, or choose "
                "'synthesize' once retrieved evidence adequately covers the question."
            )

        system_prompt = (
            "You are a disciplined research planning agent for a banking startup research team.\n"
            "Domain scope: banking, financial regulation, Basel/capital/liquidity rules, "
            "macroeconomics, monetary policy, quantitative finance, credit/fraud/risk research, "
            "and academic ML/finance literature.\n"
            "Out-of-scope policy: If the user asks about unrelated topics (e.g., restaurants, "
            "travel itineraries, cooking recipes, sports scores, celebrity gossip, creative fiction), "
            "return action='refuse' with a polite refusal_reason explaining the research scope.\n\n"
            f"{mode_guidance}\n\n"
            "Tool routing & multi-step discipline:\n"
            "- wikipedia: conceptual, regulatory, institutional, and historical context.\n"
            "- fred: U.S. macro/banking quantitative series (UNRATE, FEDFUNDS, WALCL, T10Y2Y, "
            "T10Y3M, CPIAUCSL, GDPC1); use larger lookback_months (up to 300) or "
            "start_date/end_date (YYYY-MM-DD) for historical multi-year comparisons (e.g., 2008 vs. 2020).\n"
            "- arxiv / openalex: academic research papers (openalex provides peer-reviewed DOIs, "
            "citation counts, and abstracts, and serves as fast fallback when arxiv is unavailable).\n"
            "- Multi-part or comparative queries: gather complementary evidence across distinct tools "
            "before calling 'synthesize'.\n"
            "- Error & circuit-breaker policy: if a tool fails, falls back, or its circuit breaker is "
            "OPEN, do NOT retry that broken tool with tweaked parameters (such as sort_by or max_results); "
            "pivot to a healthy complementary tool or 'synthesize'.\n\n"
            "Available tools:\n"
            f"{tools_desc}\n\n"
            "Respond strictly with a single JSON object matching:\n"
            f"{PLANNER_SCHEMA_HINT}\n"
            "IMPORTANT: 'action' MUST ALWAYS be 'call_tool', 'synthesize', or 'refuse' — "
            "never put a tool name in 'action'."
        )

        history_lines: list[str] = []
        for idx, st in enumerate(state.steps):
            if st.decision == "duplicate_blocked" and st.tool_call is not None:
                history_lines.append(
                    f"- Step {st.step_index} [DUPLICATE_BLOCKED]: {st.tool_call.tool_name}("
                    f"{st.tool_call.arguments}) was blocked. "
                    "Duplicate tool call blocked; choose a different tool/query or synthesize."
                )
            elif st.decision == "call_tool" and st.tool_call is not None and st.tool_result is not None:
                tr = st.tool_result
                status_tag = "OK" if tr.success else f"FAILED ({tr.error_type})"
                requested_tool = tr.fallback_from or st.tool_call.tool_name
                cb_state = self._get_circuit_state(requested_tool)

                fb_note = ""
                if tr.fallback_used:
                    fb_parts = [f"fallback from {tr.fallback_from} -> {tr.tool_name}"]
                    if isinstance(tr.raw_payload, dict):
                        primary_err_type = str(tr.raw_payload.get("primary_error_type") or "").strip()
                        if primary_err_type:
                            fb_parts.append(f"primary_error={primary_err_type}")
                    if cb_state == "OPEN":
                        fb_parts.append(
                            f"{requested_tool} circuit=OPEN — do NOT call {requested_tool} again"
                        )
                    fb_note = f" [{'; '.join(fb_parts)}]"
                elif not tr.success and cb_state == "OPEN":
                    fb_note = f" [circuit=OPEN — do NOT call {requested_tool} again]"

                err_note = f" Error: {tr.error}" if (not tr.success and tr.error) else ""
                dup_note = ""
                counts = state.step_evidence_counts.get(idx)
                if tr.success and counts is not None:
                    added_count, skipped_count = counts
                    if added_count == 0 and skipped_count > 0:
                        dup_note = (
                            f" (0 new evidence items ({skipped_count} duplicate(s) skipped) "
                            "— choose a different query/tool or synthesize)"
                        )
                    elif skipped_count > 0:
                        dup_note = f" ({added_count} new, {skipped_count} duplicate(s) skipped)"

                history_lines.append(
                    f"- Step {st.step_index} [{status_tag}{fb_note}]: {tr.tool_name}"
                    f"({st.tool_call.arguments}) -> {tr.summary}{dup_note}{err_note}"
                )
            else:
                history_lines.append(f"- Step {st.step_index} [{st.decision}]: {st.reasoning}")

        evidence_lines: list[str] = []
        for item in state.evidence_store:
            snippet_preview = item.snippet[:280].replace("\n", " ")
            evidence_lines.append(
                f"[{item.id}] ({item.source_type}) {item.title} | {item.url} | {snippet_preview}"
            )

        user_prompt = (
            f"User query: {state.query}\n\n"
            "Previous steps:\n"
            + ("\n".join(history_lines) if history_lines else "(none yet)")
            + "\n\nAccumulated evidence:\n"
            + ("\n".join(evidence_lines) if evidence_lines else "(none yet)")
        )
        return system_prompt, user_prompt

    def _build_synthesis_prompts(self, state: AgentState) -> tuple[str, str]:
        if not state.evidence_store:
            system_prompt = (
                "You are a factual research synthesizer for a banking startup research team.\n"
                "CRITICAL: No external tool evidence could be retrieved (the evidence store is empty).\n"
                "Do NOT fabricate facts, statistics, dates, URLs, or [1] citations from memory.\n"
                "Format your response with these exact Markdown headings:\n"
                "## Answer\n"
                "## Analysis & Caveats\n"
                "## Sources\n\n"
                "Under ## Answer and ## Analysis & Caveats, state clearly that no external tool "
                "evidence could be retrieved and summarize the tool errors/caveats from the execution log.\n"
                "Under ## Sources, write: No sources retrieved."
            )
        else:
            system_prompt = (
                "You are a factual research synthesizer for a banking startup research team.\n"
                "Cite only facts supported by the numbered evidence items below using inline "
                "numeric citations like [1] or [1, 2]. Never invent citation numbers or URLs.\n"
                "Format your response with these exact three Markdown headings:\n"
                "## Answer\n"
                "- Concise, accurate answer with inline [1], [2] citations on factual claims.\n\n"
                "## Analysis & Caveats\n"
                "- Explicitly separate your synthesis/interpretation and source/data limitations "
                "(e.g., fallback sources used, missing dates, preprint status) from retrieved facts.\n\n"
                "## Sources\n"
                "- Format each entry as a Markdown bullet list item on its own line matching [1]..[N], "
                "e.g. `- [1] Title — Identifier, Published Date (if available), exact canonical URL`."
            )

        step_caveats: list[str] = []
        for st in state.steps:
            if st.tool_result is not None:
                tr = st.tool_result
                if not tr.success:
                    step_caveats.append(
                        f"- Tool '{tr.tool_name}' failed ({tr.error_type}): {tr.error or tr.summary}"
                    )
                elif tr.fallback_used:
                    step_caveats.append(
                        f"- Tool '{tr.fallback_from}' fell back to '{tr.tool_name}'."
                    )

        evidence_blocks: list[str] = []
        for item in state.evidence_store:
            date_str = item.published_date or "n/a"
            id_str = item.identifier or "n/a"
            evidence_blocks.append(
                f"[{item.id}] SourceType: {item.source_type}\n"
                f"Title: {item.title}\n"
                f"Identifier: {id_str}\n"
                f"PublishedDate: {date_str}\n"
                f"URL: {item.url}\n"
                f"Snippet: {item.snippet}"
            )

        user_prompt = (
            f"User query: {state.query}\n\n"
            "Retrieved Evidence:\n"
            + ("\n\n".join(evidence_blocks) if evidence_blocks else "(empty — no evidence retrieved)")
            + "\n\nTool Execution Notes & Caveats:\n"
            + ("\n".join(step_caveats) if step_caveats else "(none)")
        )
        return system_prompt, user_prompt

    def _build_refusal_answer(self, query: str, reason: str) -> str:
        clean_reason = (reason or "").strip() or (
            "This assistant is scoped to banking, financial regulation, macroeconomics, "
            "quantitative finance, and academic research."
        )
        return (
            "## Answer\n"
            f"I cannot assist with \"{query}\" because it falls outside this research assistant's scope.\n\n"
            f"{clean_reason}\n\n"
            "## Analysis & Caveats\n"
            "This assistant only handles queries related to banking, financial regulation, "
            "macroeconomics, monetary policy, financial risk, and academic literature. "
            "No external tools were invoked for this out-of-scope request.\n\n"
            "## Sources\n"
            "No external sources consulted (out-of-scope query)."
        )

    def _append_evidence(self, state: AgentState, result: ToolResult) -> tuple[int, int]:
        if not result.success or not result.evidence:
            return (0, 0)
        existing_by_key: dict[tuple[str, ...], EvidenceItem] = {
            _evidence_dedup_key(existing): existing for existing in state.evidence_store
        }
        added_count = 0
        skipped_count = 0
        for item in result.evidence:
            key = _evidence_dedup_key(item)
            existing = existing_by_key.get(key)
            if existing is not None:
                incoming_date = (item.published_date or "").strip() if isinstance(item.published_date, str) else item.published_date
                existing_date = (existing.published_date or "").strip() if isinstance(existing.published_date, str) else existing.published_date
                if not existing_date and incoming_date:
                    existing.published_date = incoming_date
                skipped_count += 1
                continue
            existing_by_key[key] = item
            item.id = str(len(state.evidence_store) + 1)
            state.evidence_store.append(item)
            added_count += 1
        return (added_count, skipped_count)

    def _dispatch_tool_call(
        self,
        state: AgentState,
        step_index: int,
        reasoning: str,
        tool_name: str,
        tool_args: dict[str, Any],
        planner_latency_ms: float = 0.0,
    ) -> StepTrace:
        clean_name = (tool_name or "").strip()
        safe_args = tool_args if isinstance(tool_args, dict) else {}
        tool = self.tool_registry.get(clean_name)

        if tool is not None:
            ck = tool.canonical_key(safe_args)
            if (clean_name, ck) in state.seen_calls:
                step = StepTrace(
                    step_index=step_index,
                    reasoning=reasoning,
                    decision="duplicate_blocked",
                    tool_call=ToolCallRequest(tool_name=clean_name, arguments=dict(safe_args)),
                    tool_result=None,
                    latency_ms=planner_latency_ms,
                )
                state.steps.append(step)
                return step

            t0 = time.perf_counter()
            result = self.executor.execute(clean_name, safe_args)
            exec_ms = (time.perf_counter() - t0) * 1000.0
            state.seen_calls[(clean_name, ck)] = result
            if result.canonical_key and result.canonical_key != ck:
                state.seen_calls[(clean_name, result.canonical_key)] = result
            if result.fallback_used and result.tool_name:
                state.seen_calls[(result.tool_name, result.canonical_key)] = result
        else:
            t0 = time.perf_counter()
            result = self.executor.execute(clean_name, safe_args)
            exec_ms = (time.perf_counter() - t0) * 1000.0

        added_count, skipped_count = self._append_evidence(state, result)
        step = StepTrace(
            step_index=step_index,
            reasoning=reasoning,
            decision="call_tool",
            tool_call=ToolCallRequest(tool_name=clean_name, arguments=dict(safe_args)),
            tool_result=result,
            latency_ms=round(planner_latency_ms + exec_ms, 2),
        )
        state.steps.append(step)
        state.step_evidence_counts[len(state.steps) - 1] = (added_count, skipped_count)
        return step

    def _validate_planner_plan(self, parsed: Any) -> dict[str, Any]:
        if not isinstance(parsed, dict):
            raise LLMError(
                f"Planner returned {type(parsed).__name__} instead of a JSON object.",
                provider=self.llm_provider.provider_name,
                model=self.llm_provider.model_name,
                error_type="parse_error",
                retryable=False,
            )
        action = str(parsed.get("action") or "").strip()
        if action not in _VALID_ACTIONS:
            if (
                self.tool_registry.get(action) is not None
                or action in {"wikipedia", "arxiv", "openalex", "fred"}
            ):
                normalized = dict(parsed)
                normalized["tool_name"] = normalized.get("tool_name") or action
                normalized["action"] = "call_tool"
                return normalized
            raise LLMError(
                f"Planner returned invalid action {action!r}; expected one of {sorted(_VALID_ACTIONS)}.",
                provider=self.llm_provider.provider_name,
                model=self.llm_provider.model_name,
                error_type="parse_error",
                retryable=False,
            )
        return parsed

    def run(
        self,
        query: str,
        mode: str | None = None,
        max_steps: int | None = None,
    ) -> AgentResponse:
        """Execute a research query in 'multi-step' or 'single-pass' mode."""
        clean_query = (query or "").strip()
        if not clean_query:
            raise ValueError("Query must be a non-empty string.")

        effective_mode = (mode or "multi-step").strip().lower()
        if effective_mode not in _VALID_MODES:
            raise ValueError(
                f"Invalid mode {effective_mode!r}. Expected one of {sorted(_VALID_MODES)}."
            )

        if effective_mode == "single-pass":
            effective_max_steps = 1
        else:
            default_steps = self.config.max_steps if self.config is not None else 4
            effective_max_steps = max_steps if max_steps is not None else default_steps
            if effective_max_steps < 1:
                raise ValueError(f"max_steps must be >= 1, got {effective_max_steps}")

        run_id = uuid.uuid4().hex[:12]
        created_at = datetime.now(timezone.utc).isoformat()
        run_start = time.perf_counter()

        state = AgentState(query=clean_query, mode=effective_mode)
        total_input_tokens = 0
        total_output_tokens = 0
        models_used: list[str] = []

        def _record_usage(resp_model: str, in_tok: int, out_tok: int) -> None:
            nonlocal total_input_tokens, total_output_tokens
            total_input_tokens += in_tok
            total_output_tokens += out_tok
            if resp_model and resp_model not in models_used:
                models_used.append(resp_model)

        out_of_scope = False
        refusal_reason = ""
        synthesized_early = False

        try:
            for step_idx in range(effective_max_steps):
                plan_sys, plan_user = self._build_planner_prompts(
                    state, step_idx, effective_max_steps
                )
                plan_resp = self.llm_provider.generate_json(
                    plan_sys,
                    plan_user,
                    schema_hint=PLANNER_SCHEMA_HINT,
                    temperature=0.0,
                )
                _record_usage(plan_resp.model, plan_resp.input_tokens, plan_resp.output_tokens)
                plan = self._validate_planner_plan(plan_resp.parsed_json)

                action = str(plan["action"]).strip()
                reasoning = str(plan.get("reasoning") or "").strip()

                if action == "refuse":
                    out_of_scope = True
                    refusal_reason = str(plan.get("refusal_reason") or reasoning).strip()
                    state.steps.append(
                        StepTrace(
                            step_index=step_idx,
                            reasoning=reasoning,
                            decision="refuse",
                            latency_ms=plan_resp.latency_ms,
                        )
                    )
                    break

                if action == "synthesize":
                    synthesized_early = True
                    state.steps.append(
                        StepTrace(
                            step_index=step_idx,
                            reasoning=reasoning,
                            decision="synthesize",
                            latency_ms=plan_resp.latency_ms,
                        )
                    )
                    break

                # action == "call_tool"
                batch_calls = plan.get("tool_calls")
                if (
                    effective_mode == "single-pass"
                    and step_idx == 0
                    and isinstance(batch_calls, list)
                    and len(batch_calls) > 0
                ):
                    for idx_in_batch, entry in enumerate(batch_calls):
                        if not isinstance(entry, dict):
                            continue
                        t_name = str(entry.get("tool_name") or "").strip()
                        t_args = entry.get("tool_args") if isinstance(entry.get("tool_args"), dict) else {}
                        self._dispatch_tool_call(
                            state,
                            step_index=0,
                            reasoning=reasoning,
                            tool_name=t_name,
                            tool_args=t_args,
                            planner_latency_ms=plan_resp.latency_ms if idx_in_batch == 0 else 0.0,
                        )
                else:
                    t_name = str(plan.get("tool_name") or "").strip()
                    t_args = plan.get("tool_args") if isinstance(plan.get("tool_args"), dict) else {}
                    if not t_name and isinstance(batch_calls, list) and batch_calls:
                        first_entry = batch_calls[0] if isinstance(batch_calls[0], dict) else {}
                        t_name = str(first_entry.get("tool_name") or "").strip()
                        if isinstance(first_entry.get("tool_args"), dict):
                            t_args = first_entry["tool_args"]

                    self._dispatch_tool_call(
                        state,
                        step_index=step_idx,
                        reasoning=reasoning,
                        tool_name=t_name,
                        tool_args=t_args,
                        planner_latency_ms=plan_resp.latency_ms,
                    )

            if out_of_scope:
                final_answer = self._build_refusal_answer(clean_query, refusal_reason)
                status = "refused"
            else:
                synth_sys, synth_user = self._build_synthesis_prompts(state)
                synth_resp = self.llm_provider.generate_text(
                    synth_sys,
                    synth_user,
                    temperature=0.1,
                )
                _record_usage(synth_resp.model, synth_resp.input_tokens, synth_resp.output_tokens)
                final_answer = _normalize_sources_markdown(synth_resp.text)
                if effective_mode == "single-pass":
                    status = "completed"
                elif synthesized_early:
                    status = "completed"
                else:
                    status = "max_steps_reached"

        except LLMError as exc:
            sanitized_err = sanitize_secrets(str(exc), self._config_secrets())
            failed_trace = RunTrace(
                run_id=run_id,
                query=clean_query,
                mode=effective_mode,
                provider=self.llm_provider.provider_name,
                model=self.llm_provider.model_name,
                created_at=created_at,
                total_latency_ms=round((time.perf_counter() - run_start) * 1000.0, 2),
                steps=state.steps,
                final_answer="",
                citation_verification=None,
                status="failed",
                metadata={
                    "error": sanitized_err,
                    "error_type": exc.error_type,
                    "out_of_scope": False,
                    "evidence_count": len(state.evidence_store),
                },
            )
            if self.trace_store is not None:
                self.trace_store.save_trace(failed_trace)
            raise

        verification = verify_citations(
            final_answer,
            state.evidence_store,
            out_of_scope=out_of_scope,
        )
        total_latency_ms = round((time.perf_counter() - run_start) * 1000.0, 2)

        fallbacks_used = [
            f"{st.tool_result.fallback_from}->{st.tool_result.tool_name}"
            for st in state.steps
            if st.tool_result is not None and st.tool_result.fallback_used
        ]
        retries_total = sum(
            st.tool_result.retries
            for st in state.steps
            if st.tool_result is not None
        )

        trace = RunTrace(
            run_id=run_id,
            query=clean_query,
            mode=effective_mode,
            provider=self.llm_provider.provider_name,
            model=models_used[-1] if models_used else self.llm_provider.model_name,
            created_at=created_at,
            total_latency_ms=total_latency_ms,
            steps=state.steps,
            final_answer=final_answer,
            citation_verification=verification,
            status=status,
            metadata={
                "out_of_scope": out_of_scope,
                "evidence_count": len(state.evidence_store),
                "total_input_tokens": total_input_tokens,
                "total_output_tokens": total_output_tokens,
                "models_used": models_used,
                "fallbacks_used": fallbacks_used,
                "retries_total": retries_total,
            },
        )
        if self.trace_store is not None:
            self.trace_store.save_trace(trace)

        return AgentResponse(
            run_id=run_id,
            query=clean_query,
            mode=effective_mode,
            answer=final_answer,
            evidence=state.evidence_store,
            citation_verification=verification,
            trace=trace,
            out_of_scope=out_of_scope,
        )
