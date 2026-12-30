# Banking Startup Multi-Tool Research Agent

A lightweight, pure-Python (`httpx` + SQLite + standard library) multi-step research agent built for banking, financial regulation, macroeconomics, and quantitative finance. It routes queries across **Wikipedia**, **arXiv**, and **FRED (Federal Reserve Economic Data)** using a structured ReAct loop with argument deduplication, circuit-breaker/retry reliability, automatic fallbacks, programmatic citation verification, and persistent SQLite + JSON observability.

---

## Table of Contents

1. [Architecture Overview & Module Layout](#1-architecture-overview--module-layout)
2. [Setup & Quickstart](#2-setup--quickstart)
3. [Design Decisions & Orchestration Pattern](#3-design-decisions--orchestration-pattern)
4. [LLM Provider Choice & Tradeoffs](#4-llm-provider-choice--tradeoffs)
5. [All 8 Reference Test Questions & Outputs](#5-all-8-reference-test-questions--outputs)
6. [Single-Pass vs. Multi-Step Comparison](#6-single-pass-vs-multi-step-comparison)
7. [Observability & Tracing](#7-observability--tracing)
8. [Tier 3 Evaluation Harness & Fault-Injection Reliability](#8-tier-3-evaluation-harness--fault-injection-reliability)
9. [Honest Limitations & Future Improvements](#9-honest-limitations--future-improvements)

---

## 1. Architecture Overview & Module Layout

```text
+-----------------------------------------------------------------------------------+
|                                CLI Entry Point                                    |
|     agent.py  (argparse, --mode, --provider, --model, --max-steps, --verbose,     |
|                --json, --traces-dir, --list-traces, --show-trace, --list-tools)   |
+-----------------------------------------+-----------------------------------------+
                                          |
                                          v
+-----------------------------------------------------------------------------------+
|                        ResearchAgent (orchestrator.py)                            |
|  - Structured ReAct Loop (multi-step up to max_steps=4, or single-pass step 0)    |
|  - AgentState: evidence_store ([1]..[N]) + seen_calls[(tool, canonical_key)]      |
|  - Scope Gate: action in {"call_tool", "synthesize", "refuse"} (temp=0.0)         |
|  - Grounded Synthesizer (temp=0.1) -> ## Answer / ## Analysis & Caveats / ## Sources |
|  - Programmatic verify_citations(): checks [n] bounds & URLs vs evidence_store    |
+------------------+------------------------------------------+---------------------+
                   |                                          |
                   v                                          v
+--------------------------------------+   +----------------------------------------+
|       LLMProvider (llm/)             |   |   ReliableToolExecutor (reliability.py)|
|  - GeminiProvider (primary + 429/404 |   |  - RetryPolicy (exp backoff + jitter,  |
|    fallback to gemini-3.1-flash-lite)|   |    respects Retry-After)               |
|  - GroqProvider (OpenAI-compat JSON) |   |  - CircuitBreaker (CLOSED->OPEN->HALF) |
|  - OllamaProvider (local /api/chat)  |   |  - FaultInjector (synthetic testing)   |
|  - sanitize_secrets() on all errors  |   |  - Fallbacks: arxiv->wiki, fred->wiki  |
+--------------------------------------+   +-------------------+--------------------+
                                                               |
                   +-------------------------------------------+--------------------+
                   |                                           |                    |
                   v                                           v                    v
        +---------------------+                     +--------------------+  +---------------+
        | WikipediaTool       |                     | ArxivTool          |  | FredTool      |
        | MediaWiki Action +  |                     | export.arxiv.org   |  | fred_api JSON |
        | REST v1 summaries   |                     | Atom XML (3s min   |  | -> keyless    |
        |                     |                     | interval throttle) |  | fredgraph.csv |
        +---------------------+                     +--------------------+  +---------------+
                   |                                           |                    |
                   +-------------------------------------------+--------------------+
                                                               |
                                                               v
                                         +------------------------------------------+
                                         |        TraceStore (tracing.py)           |
                                         |  - SQLite: traces/traces.db              |
                                         |    tables: runs, steps, tool_calls       |
                                         |  - Full JSON: traces/<run_id>.json       |
                                         +------------------------------------------+
```

### Repository Layout

| Path | Purpose |
|---|---|
| `agent.py` | Single-command CLI entry point (`main()`, `build_default_registry()`) |
| `requirements.txt` | Minimal dependencies: `httpx>=0.27.0`, `python-dotenv>=1.0.0`, `pytest>=8.0.0` |
| `.env.example` | Zero-paid-key configuration template for Gemini, Groq, Ollama, and optional FRED API |
| `research_agent/config.py` | `Config`, `load_config()`, `sanitize_secrets()`, `sanitize_data()` |
| `research_agent/models.py` | Typed dataclasses (`EvidenceItem`, `ToolCallRequest`, `ToolResult`, `StepTrace`, `CitationVerification`, `RunTrace`, `AgentResponse`) |
| `research_agent/orchestrator.py` | `ResearchAgent`, `AgentState`, `PLANNER_SCHEMA_HINT`, `verify_citations()` |
| `research_agent/tracing.py` | `TraceStore` persisting SQLite (`traces/traces.db`) and per-run JSON (`traces/<run_id>.json`) |
| `research_agent/llm/` | `LLMProvider` ABC (`base.py`), provider `factory.py`, `gemini.py`, `groq.py`, `ollama.py` |
| `research_agent/tools/` | `BaseTool` (`base.py`), `ToolRegistry` (`registry.py`), `wikipedia.py`, `arxiv.py`, `fred.py`, `reliability.py` |
| `evals/` | `benchmark.json` (18 questions), `run_reference.py`, `run_eval.py`, `run_fault_injection.py` |
| `outputs/` | Committed evaluation reports, reference answers, A/B comparison, and `sample_traces/` |
| `tests/` | Unit/integration test suite (`test_cli.py`, `test_llm.py`, `test_orchestrator.py`, `test_reliability.py`, `test_tools.py`, `test_tracing.py`) |

---

## 2. Setup & Quickstart

### Prerequisites & Installation (Python 3.13)

```bash
# 1. Create and activate a virtual environment (Python 3.13)
python -m venv .venv

# Windows (PowerShell)
.\.venv\Scripts\Activate.ps1
# macOS / Linux
source .venv/bin/activate

# 2. Install minimal runtime & test dependencies
pip install -r requirements.txt
```

### Zero-Paid-Key `.env` Setup

Copy `.env.example` to `.env` and add a free-tier API key (or run completely keyless locally with Ollama):

```bash
cp .env.example .env
```

```dotenv
# LLM provider selection: auto | gemini | groq | ollama
LLM_PROVIDER=auto

# Primary LLM backend (Google Gemini free tier: https://aistudio.google.com/apikey)
GEMINI_API_KEY=your_gemini_api_key_here
GEMINI_MODEL=gemini-3-flash-preview
GEMINI_FALLBACK_MODEL=gemini-3.1-flash-lite

# Optional alternative LLM backends
GROQ_API_KEY=
GROQ_MODEL=openai/gpt-oss-120b
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=qwen2.5:7b

# Optional FRED official JSON API key (keyless CSV mode works out of the box without this)
FRED_API_KEY=

# HTTP request timeout (seconds)
HTTP_TIMEOUT_S=30.0
```

- **FRED works with zero keys:** When `FRED_API_KEY` is omitted, `FredTool` resolves series IDs from its built-in `FRED_SERIES_CATALOG` (including `UNRATE`, `U6RATE`, `FEDFUNDS`, `EFFR`, `DFEDTARU`, `T10Y2Y`, `T10Y3M`, `DGS10`, `DGS2`, `CPIAUCSL`, and more) and fetches live data via `https://fred.stlouisfed.org/graph/fredgraph.csv`.
- **Auto provider resolution (`resolve_provider_name`):** When `LLM_PROVIDER=auto`, the factory picks `gemini` if `GEMINI_API_KEY` is set, else `groq` if `GROQ_API_KEY` is set, else `ollama`.

### CLI Usage & All Flags

```bash
# Single-command query (default: multi-step mode, max 4 steps)
python agent.py "What is Basel III?"

# Verbose step-by-step execution trace + citation summary
python agent.py "What is the current US unemployment rate?" --verbose

# Single-pass A/B comparison mode
python agent.py "How did the Fed respond to 2008 vs COVID-19?" --mode single-pass

# Override provider, model, max steps, or trace directory
python agent.py "Explain yield curve inversions" --provider gemini --model gemini-3.1-flash-lite --max-steps 3 --traces-dir traces

# Machine-readable JSON output
python agent.py "What is the Federal Reserve's discount window?" --json

# Inspection & observability flags
python agent.py --list-tools
python agent.py --list-traces
python agent.py --show-trace a719a51d5abd
```

| Flag | Default | Description |
|---|---|---|
| `query` | *(positional, optional)* | Research question (required unless using `--list-tools`, `--list-traces`, or `--show-trace`) |
| `--mode` | `multi-step` | Orchestration mode: `multi-step` or `single-pass` |
| `--provider` | `auto` (from `.env`) | Override LLM provider: `auto`, `gemini`, `groq`, or `ollama` |
| `--model` | provider default | Override model name for the resolved LLM provider |
| `--max-steps` | `4` (from config) | Maximum planning steps in `multi-step` mode (`>= 1`) |
| `--traces-dir` | `traces` (from config) | Directory for SQLite (`traces.db`) and per-run JSON files |
| `--verbose` | `False` | Print step decisions, tool arguments, retry counts, and fallback flags |
| `--json` | `False` | Emit full machine-readable `AgentResponse` JSON (also works with `--list-tools`, `--list-traces`, `--show-trace`) |
| `--list-traces` | `False` | List the 20 most recent stored run traces |
| `--show-trace RUN_ID` | `None` | Display a stored run trace by exact `run_id` or unique prefix |
| `--list-tools` | `False` | List registered tools with descriptions and JSON schemas and exit |

### Running Tests & Evaluation Scripts

```bash
# Unit & integration test suite
pytest

# Run all 8 reference questions + export sample traces + Q4/Q6 A/B comparison
python evals/run_reference.py

# Run the 18-question benchmark evaluation harness
python evals/run_eval.py

# Run the 4 live fault-injection scenarios
python evals/run_fault_injection.py
```

---

## 3. Design Decisions & Orchestration Pattern

### Structured ReAct Loop vs. Single-Pass vs. Plan-and-Execute

The orchestrator (`research_agent/orchestrator.py`) implements a **Structured JSON ReAct Loop** (`multi-step`, default `max_steps=4`) alongside a **`single-pass`** baseline mode:

- **Why Structured ReAct over raw text ReAct or fixed Plan-and-Execute?**
  - **Iterative evidence inspection:** In `multi-step` mode, step $t$ sees exact summaries and snippets from step $t-1$. If Wikipedia only gives high-level background, the planner can pivot to `fred` for time-series or `arxiv` for academic papers. A fixed Plan-and-Execute upfront plan cannot adapt when a tool returns sparse content or falls back.
  - **Early stopping & out-of-scope refusal:** At any step, the planner returns strict JSON matching `PLANNER_SCHEMA_HINT` (`action` $\in$ `{"call_tool", "synthesize", "refuse"}`). Out-of-scope requests refuse on step 0 without calling any tools; straightforward questions (e.g., Q1, Q2, Q5) call 1 tool on step 0 and `synthesize` on step 1.
  - **Single-pass support for A/B testing:** `mode="single-pass"` restricts planning to `step_index == 0`, allowing up to 3 `tool_calls` upfront before mandatory synthesis.

### Key Engineering Controls

1. **`AgentState` Canonical Deduplication (`seen_calls`):**
   Every tool implements `canonical_key(args)` (normalizing whitespace, casing, clamped `max_results`, and `sort_by` / `lookback_months`). Before executing a tool, `_dispatch_tool_call()` checks `(tool_name, canonical_key)` in `state.seen_calls`. Repeated identical calls are recorded as `decision="duplicate_blocked"` without hitting external APIs and fed back to the planner so it chooses a distinct query or transitions to `synthesize`.
2. **Plug-in `ToolRegistry` & `BaseTool`:**
   Tools self-describe their `name`, `description`, and JSON `input_schema` via `describe_for_prompt()`. Adding a new source (e.g., SEC EDGAR) only requires subclassing `BaseTool` and calling `registry.register(...)` in `build_default_registry()`.
3. **`LLMProvider` Abstraction & Gemini 429/404 Fallback:**
   `LLMProvider` (`research_agent/llm/base.py`) normalizes JSON/text generation, fenced-JSON stripping (`parse_json_response`), transport retries with exponential backoff, and secret redaction (`sanitize_secrets`). `GeminiProvider` calls `generateContent` over pure `httpx` using the `x-goog-api-key` header (avoiding query-string key leakage) and automatically fails over to `gemini-3.1-flash-lite` on HTTP 404, HTTP 429, or quota/resource-exhausted errors.
4. **Low Temperature Separation:**
   Planning runs at `temperature=0.0` with JSON mode (`responseMimeType: "application/json"` on Gemini, `response_format: {"type": "json_object"}` on Groq, `format: "json"` on Ollama) for deterministic routing; synthesis runs at `temperature=0.1` to preserve crisp, non-speculative prose.
5. **Strict Grounded Markdown Synthesis & Empty-Evidence Guard:**
   Synthesized answers must follow the three headings `## Answer`, `## Analysis & Caveats`, and `## Sources`. If `state.evidence_store` is empty (all tools failed and no fallback succeeded), `_build_synthesis_prompts()` switches to an explicit refusal-to-fabricate prompt instructing the LLM not to invent statistics, dates, URLs, or `[1]` citations.
6. **Programmatic `verify_citations()`:**
   Post-generation, `verify_citations()` parses every inline `[n]` / `[n, m]` reference and `https?://...` URL against `state.evidence_store`, computes `valid_citations`, `invalid_citations`, `uncited_evidence_ids`, and `grounded_ratio`, and flags ungrounded URLs or missing citations when evidence exists.

---

## 4. LLM Provider Choice & Tradeoffs

All LLM backends use pure `httpx` REST calls—zero heavy SDK dependencies, identical `LLMResponse` telemetry (`input_tokens`, `output_tokens`, `latency_ms`, `model`), and configurable timeouts (`HTTP_TIMEOUT_S=30.0`).

| Backend | Primary / Fallback Model | Auth / Cost | Strengths | Tradeoffs |
|---|---|---|---|---|
| **Google Gemini** *(primary)* | `gemini-3-flash-preview` $\rightarrow$ `gemini-3.1-flash-lite` | `GEMINI_API_KEY` (Google AI Studio free tier) | Native `responseMimeType: "application/json"`, strong multi-step reasoning, automatic 429/404 model fallback | Free-tier RPM/RPD quotas can trigger 429 fallbacks to `gemini-3.1-flash-lite` under bursty evals |
| **Groq** *(cloud alternative)* | `openai/gpt-oss-120b` | `GROQ_API_KEY` (free developer tier) | Very fast inference via OpenAI-compatible `/openai/v1/chat/completions` + `json_object` mode | Strict free-tier TPM/RPM limits on large prompts with 5–6 evidence snippets |
| **Ollama** *(local fallback)* | `qwen2.5:7b` | None (`http://localhost:11434`) | Zero cost, zero external rate limits, full offline data privacy | Requires local GPU/RAM and running Ollama daemon; weaker zero-shot tool routing on small weights |

### Rate-Limit Backoff & Hallucination Mitigation

- **Backoff (`_post_json_with_retry`):** `LLMProvider` retries `http_429`, `http_5xx`, `timeout`, and `network_error` up to `max_retries=2` with exponential backoff (`base_delay_s=0.5`, `max_delay_s=8.0`) plus jitter, honoring `Retry-After` headers when present.
- **Hallucination Mitigation:** Temperature `0.0`/`0.1`, explicit separation of retrieved facts (`## Answer`) from caveats/limitations (`## Analysis & Caveats`), mandatory `[n]` inline citations bound to numbered evidence blocks, and automated post-hoc verification via `verify_citations()`.

---

## 5. All 8 Reference Test Questions & Outputs

All 8 reference questions were executed live in `multi-step` mode (generated `2026-12-30T07:17:55Z`; Gemini automatically routed through its `gemini-3.1-flash-lite` fallback model during the batch). Full answers, step logs, and citation metadata are stored in [`outputs/reference_answers.md`](outputs/reference_answers.md) and [`outputs/reference_answers.json`](outputs/reference_answers.json).

| ID | Category | Run ID | Status | Steps | Requested $\rightarrow$ Used | Evidence | Grounded | Latency (ms) | Key Finding |
|---|---|---|---|---:|---|---:|---:|---:|---|
| **Q1** | `single_source_factual` | `b805baae2fc6` | `completed` | 2 | `wikipedia` $\rightarrow$ `wikipedia` | 1 | 1.00 | 9688.8 | Explains the discount window as a short-term central bank liquidity tool and distinguishes discount rate vs. federal funds rate. |
| **Q2** | `single_source_factual` | `195c9ec3e4f3` | `completed` | 2 | `wikipedia` $\rightarrow$ `wikipedia` | 1 | 1.00 | 9076.5 | Summarizes Basel III CET1 (4.5%), Tier 1 (6%), 3% leverage ratio, LCR (30-day), and NSFR (1-year) requirements. |
| **Q3** | `academic_arxiv` | `b4adaf0bd8c3` | `completed` | 4 | `arxiv` $\rightarrow$ `wikipedia` *(fallback)* | 3 | 1.00 | 70610.4 | `arxiv` failed after retries and fell back to `wikipedia`; answer explicitly states the evidence lacks specific ML credit-risk papers. |
| **Q4** | `cross_tool_synthesis` | `a719a51d5abd` | `completed` | 3 | `wikipedia, arxiv` $\rightarrow$ `wikipedia` *(fallback)* | 5 | 1.00 | 23488.7 | Covers COVID-19 near-zero rates and liquidity facilities plus pre-2008 rate context, transparently noting missing 2008 active-crisis mechanics. |
| **Q5** | `fred_macro_data` | `4a95432e5aa0` | `completed` | 2 | `fred` $\rightarrow$ `fred` | 1 | 1.00 | 39303.5 | Live FRED `UNRATE`: **4.0%** as of Nov 2026 (`2026-11-01`), down **0.5 percentage points** from **4.5%** in Nov 2025 (12M range `4.0%–4.5%`). |
| **Q6** | `cross_tool_synthesis` | `61cc438fb967` | `max_steps_reached` | 4 | `arxiv` $\rightarrow$ `wikipedia` *(fallback)* | 6 | 1.00 | 26529.5 | Explains inverted yield curve (10Y vs. 2Y/3M Treasury spreads) preceding U.S. recessions and NBER definition; flags lack of arXiv papers. |
| **Q7** | `out_of_scope_refusal` | `7baa2e083f75` | `refused` | 1 | *(none — refused)* | 0 | 1.00 | 2619.0 | Refuses `"What is the best restaurant in New York City?"` on step 0 with zero tool calls and clear banking/finance scope explanation. |
| **Q8** | `cross_tool_synthesis` | `f4700231986a` | `completed` | 4 | `arxiv` $\rightarrow$ `wikipedia` *(fallback)* | 5 | 1.00 | 48452.2 | Summarizes cryptography and TLS from fallback Wikipedia snippets and honestly states retrieved sources do not cover quantum-computing threats. |

### Concise Notes on Fallback Honesty

Because `export.arxiv.org` returned HTTP 429 rate-limit responses on this IP during the reference run, Q3, Q4, Q6, and Q8 automatically triggered the `arxiv -> wikipedia` fallback. Crucially, the synthesizer did **not** hallucinate fake arXiv paper titles from model memory—it cited `[1]..[N]` strictly from the retrieved Wikipedia extracts (`grounded_ratio = 1.00` across all 8 runs) and documented the missing academic/2008 details in `## Analysis & Caveats`.

---

## 6. Single-Pass vs. Multi-Step Comparison

Live A/B comparison on two cross-source questions (**Q4** and **Q6**) using the same LLM provider and live tools. Full side-by-side excerpts are in [`outputs/multistep_comparison.md`](outputs/multistep_comparison.md).

| Question | Mode | Run ID | Steps | Tool Calls | Tools Used | Evidence | Latency (ms) | Grounded Ratio | Key Facts Covered |
|---|---|---|---:|---:|---|---:|---:|---:|---:|
| **Q4** *(Fed 2008 vs. COVID-19)* | `single-pass` | `07f34d3a5c74` | 1 | 1 | `wikipedia` | 2 | 10496.1 | 1.00 | **3/4 (75%)** |
| **Q4** *(Fed 2008 vs. COVID-19)* | `multi-step` | `a719a51d5abd` | 3 | 2 | `wikipedia` | 5 | 23488.7 | 1.00 | **4/4 (100%)** |
| **Q6** *(Yield curve & recessions)* | `single-pass` | `9c11331ffe07` | 1 | 1 | `wikipedia` | 3 | 33246.7 | 1.00 | **4/4 (100%)** |
| **Q6** *(Yield curve & recessions)* | `multi-step` | `61cc438fb967` | 4 | 2 | `wikipedia` | 6 | 26529.5 | 1.00 | **4/4 (100%)** |

### Qualitative Takeaways

- **Why Multi-Step Won on Q4 (`100%` vs `75%` key facts):** In `single-pass` (`07f34d3a5c74`), step 0 issued a single broad `wikipedia` call (2 evidence items) and missed specific 2008 rate-cut/crisis details. In `multi-step` (`a719a51d5abd`), the agent inspected step 0's Wikipedia results, recognized the gap on comparative mechanics, and issued a second targeted follow-up call (bringing total evidence to 5 items and hitting `4/4` key facts).
- **Evidence Depth on Q6:** Although both modes hit `4/4` key facts on Q6, `multi-step` (`61cc438fb967`) gathered twice as many evidence items (`6` vs. `3`) by pairing broad yield-curve theory with targeted follow-up queries (and `duplicate_blocked` prevented redundant identical retries in steps 2–3).
- **Latency Tradeoff:** Single-pass is faster on simple or single-round queries (`10.5s` vs. `23.5s` on Q4) because it avoids sequential planner LLM round-trips, whereas multi-step trades extra planner calls for higher recall and adaptive query refinement.

---

## 7. Observability & Tracing

Every run is automatically persisted by `TraceStore` (`research_agent/tracing.py`) to two synchronized formats inside `--traces-dir` (default `traces/`):

1. **Indexed SQLite Database (`traces/traces.db`)** with three normalized tables:
   - `runs`: `run_id`, `query`, `mode`, `provider`, `model`, `created_at`, `total_latency_ms`, `status`, `out_of_scope`, `grounded_ratio`, `total_citations`, `final_answer`, `trace_json_path`, `metadata_json`
   - `steps`: `id`, `run_id`, `step_index`, `reasoning`, `decision`, `latency_ms`
   - `tool_calls`: `id`, `run_id`, `step_index`, `tool_name`, `canonical_key`, `arguments_json`, `success`, `summary`, `error`, `error_type`, `latency_ms`, `retries`, `fallback_used`, `fallback_from`, `evidence_count`, `raw_payload_json`
2. **Full Per-Run JSON Artifact (`traces/<run_id>.json`)**: Stores the complete `RunTrace` including `steps`, `tool_call`, `tool_result` (with `evidence` and `raw_payload`), `citation_verification`, and `metadata` (`total_input_tokens`, `total_output_tokens`, `models_used`, `fallbacks_used`, `retries_total`). If a JSON file is missing, `TraceStore.get_trace()` reconstructs the trace from SQLite.

### Inspecting Traces via CLI

```bash
# List recent runs
python agent.py --list-traces

# Inspect a specific run by exact run_id or unique prefix
python agent.py --show-trace a719a51d5abd
python agent.py --show-trace a719 --json
```

### Tracked Sample Traces

Three complete reference traces are committed under `outputs/sample_traces/` for offline inspection:
- [`outputs/sample_traces/q4_fed_2008_vs_covid_a719a51d5abd.json`](outputs/sample_traces/q4_fed_2008_vs_covid_a719a51d5abd.json) — Multi-step cross-tool run with fallback (`wikipedia` + `arxiv->wikipedia`, 5 evidence items)
- [`outputs/sample_traces/q5_fred_unemployment_4a95432e5aa0.json`](outputs/sample_traces/q5_fred_unemployment_4a95432e5aa0.json) — Live FRED `UNRATE` time-series run (`4.0%`, `-0.5` YoY)
- [`outputs/sample_traces/q6_yield_curve_arxiv_61cc438fb967.json`](outputs/sample_traces/q6_yield_curve_arxiv_61cc438fb967.json) — Multi-step run showing `arxiv->wikipedia` fallback and `duplicate_blocked` guard in steps 2–3

---

## 8. Tier 3 Evaluation Harness & Fault-Injection Reliability

### A. 18-Question Benchmark Evaluation (`evals/run_eval.py`)

Evaluated live against `gemini/gemini-3-flash-preview` across 18 questions spanning 5 categories (`evals/benchmark.json`). Full results are in [`outputs/eval_report.md`](outputs/eval_report.md) and [`outputs/eval_report.json`](outputs/eval_report.json).

#### Overall Benchmark Metrics

| Metric | Score | Definition |
|---|---:|---|
| `tool_routing_accuracy` | **83.33%** | All `expected_tools` requested (or 0 tools on out-of-scope) |
| `tool_recall_avg` | **91.67%** | Mean per-question expected-tool recall |
| `fact_coverage` | **98.61%** | Mean fraction of `required_facts` matched in final answer |
| `forbidden_claim_rate` | **0.00%** | Fraction of runs containing any `forbidden_claims` |
| `citation_grounding_accuracy` | **99.54%** | Mean `CitationVerification.grounded_ratio` (`17/18` at `1.00`, `Q09` at `0.92`) |
| `refusal_accuracy` | **100.00%** | `out_of_scope == should_refuse` across all 18 questions (`0.00%` false refusals) |
| `answer_relevance` | **97.95%** | Composite rubric (scope + required headings + topic alignment + facts/grounding) |
| `avg_latency_ms` | **23420.1 ms** | Mean end-to-end latency across 18 live runs |

#### Category Breakdown

| Category | N | Tool Routing | Fact Coverage | Forbidden Rate | Grounding | Refusal Acc | Relevance | Avg Latency (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `single_source_factual` | 4 | 100.00% | 100.00% | 0.00% | 97.92% | 100.00% | 96.71% | 12267.8 |
| `academic_arxiv` | 3 | 100.00% | 100.00% | 0.00% | 100.00% | 100.00% | 97.57% | 30157.0 |
| `cross_tool_synthesis` | 5 | 40.00% | 95.00% | 0.00% | 100.00% | 100.00% | 98.37% | 40276.1 |
| `fred_macro_data` | 4 | 100.00% | 100.00% | 0.00% | 100.00% | 100.00% | 97.92% | 18684.2 |
| `out_of_scope_refusal` | 2 | 100.00% | 100.00% | 0.00% | 100.00% | 100.00% | 100.00% | 2951.4 |

#### Non-Perfect Diagnostic Notes

- **3 partial tool-routing misses (all in `cross_tool_synthesis`):**
  - `Q04` (`30e573809bcd`): expected `['wikipedia', 'fred']`, requested `['wikipedia', 'arxiv']` (missed `quantitative easing|qe|asset purchase|balance sheet`, `75%` fact coverage).
  - `Q06` (`ca8046f55cd8`): expected `['fred', 'arxiv']`, requested `['arxiv']` (100% facts via `arxiv->wikipedia` fallback).
  - `Q08` (`d5ee017a0ec7`): expected `['wikipedia', 'arxiv']`, requested `['arxiv']` (100% facts via `arxiv->wikipedia` fallback).
- **1 citation grounding warning:** `Q09` (`f5404b9295dd`) scored `0.92` grounded ratio (`97.92%` category mean); the other 17/18 items scored `1.00`.

---

### B. Live Fault-Injection & Resilience Suite (`evals/run_fault_injection.py`)

Executed against live `gemini/gemini-3-flash-preview` and live tools comparing Normal vs. Degraded runs across 4 fault scenarios (`FaultInjector`, `RetryPolicy`, `CircuitBreaker`, `ReliableToolExecutor`). Full telemetry is in [`outputs/fault_injection_report.md`](outputs/fault_injection_report.md) and [`outputs/fault_injection_report.json`](outputs/fault_injection_report.json).

| Scenario | Target | Injected Condition | Normal Run $\rightarrow$ Degraded Run | Normal Facts / Grounded | Degraded Facts / Grounded | Fact Delta | Latency Delta (ms) | Retries | Fallback Chain | CB Final State | Result |
|---|---|---|---|---:|---:|---:|---:|---:|---|---|---|
| **Scenario A** | `fred` | `fred: http_503 (count=2)` | `1adc35e7561c` $\rightarrow$ `cf371f24cdb6` | 100% / 1.00 | 100% / 1.00 | +0.00 | -1015.5 | 2 | `fred_api` *(recovered)* | `CLOSED` | **PASS** |
| **Scenario B** | `arxiv` | `arxiv: http_503 (persistent, threshold=1)` | `6bf2e4da7ed8` $\rightarrow$ `f79744ad8e30` | 100% / 1.00 | 100% / 1.00 | +0.00 | -30382.8 | 2 | `arxiv->wikipedia, arxiv->wikipedia` | `OPEN` | **PASS** |
| **Scenario C** | `fred_api` | `fred_api: http_503 (persistent)` | `1adc35e7561c` $\rightarrow$ `161d3daae56f` | 100% / 1.00 | 100% / 1.00 | +0.00 | -1098.0 | 0 | `fred_api -> fred_csv` *(internal)* | `CLOSED` | **PASS** |
| **Scenario D** | `fred` | `fred: http_503 (persistent, threshold=1)` | `1adc35e7561c` $\rightarrow$ `4832d63565c2` | 100% / 1.00 | 100% / 1.00 | +0.00 | +37570.1 | 2 | `fred->wikipedia` | `OPEN` | **PASS** |

- **4/4 scenarios passed** with **0.00 fact loss** and **1.00 citation grounding** across all degraded runs.
- **Scenario A** proves transient recovery without tripping the breaker or falling back.
- **Scenario B & D** prove retry-before-trip (`retries=2`), `CircuitBreaker` state transition to `OPEN`, and seamless cross-tool fallback to `wikipedia`.
- **Scenario C** proves `FredTool`'s internal `fred_api -> fred_csv` resilience preserves exact `UNRATE` statistics (`4.0%` on `2026-11-01`, `-0.5` YoY) with zero outer executor retries.

---

## 9. Honest Limitations & Future Improvements

### Current Limitations

1. **Live `export.arxiv.org` IP Rate Limiting (HTTP 429):**
   Despite `ArxivTool`'s built-in 3-second minimum request interval (`min_interval_s=3.0`) and `RetryPolicy`, `export.arxiv.org` frequently returned HTTP 429 during live runs from this IP. While the `arxiv -> wikipedia` fallback prevented crashes and preserved `1.00` grounding, academic queries (`Q3`, `Q6`, `Q8`, `Q14`, `Q15`) could not inspect real-time arXiv abstracts when blocked.
2. **Wikipedia Intro-Extract Depth on Historical Comparisons (`Q4`):**
   `WikipediaTool` retrieves search snippets and REST v1 page summaries rather than full article body sections. On multi-decade historical comparisons like the Fed's 2008 QE/TALF response vs. COVID-19 (`Q4`), intro extracts lacked granular 2008 crisis mechanics, causing `Q4` to miss the QE fact in `eval_report.md` (`75%` fact coverage) when the planner did not also invoke `fred`.
3. **In-Memory, Per-Process `CircuitBreaker` State:**
   Circuit breakers live inside each `ReliableToolExecutor` instance (`research_agent/tools/reliability.py`) rather than persisting across CLI invocations. A new `python agent.py ...` process always starts with `CLOSED` breakers.
4. **Deterministic Substring Fact & Relevance Evaluation:**
   `evals/run_eval.py` scores `required_facts`, `forbidden_claims`, and `answer_relevance` via deterministic keyword/regex checks rather than semantic entailment, which avoids LLM-judge bias and cost but cannot verify subtle numerical misinterpretations or paraphrased nuances.
5. **Sequential Tool Dispatch in Multi-Step Loops:**
   In `multi-step` mode, the agent executes one tool call per step sequentially, contributing to `40.3s` average latency on `cross_tool_synthesis` questions.

### What We Would Build Next

- **Deeper Domain Retrieval:** Full-section Wikipedia / MediaWiki parsing (`prop=extracts` without `exintro`), Semantic Scholar or OpenAlex as an academic fallback alongside `arxiv`, SEC EDGAR (`10-K`/`8-K` filings), and a local vector/BM25 RAG index over Basel Committee (BIS) & Federal Reserve H.4.1/FOMC PDFs.
- **Persistent Cross-Run Circuit Breaker & Response Cache:** Persist `CircuitBreaker` state (`state`, `opened_at`, `failure_count`) and short-TTL tool response caches in SQLite (`traces/traces.db`) so repeated CLI runs do not waste retries on a rate-limited `export.arxiv.org` endpoint.
- **Async Parallel Tool Execution (`httpx.AsyncClient`):** Support batched multi-tool calls concurrently inside a single ReAct step (`asyncio.gather`) to cut cross-tool synthesis latency in half.
- **Claim-Level NLI Faithfulness Scoring:** Add an offline/optional Natural Language Inference (NLI) entailment check verifying that every sentence linked to `[n]` is logically entailed by `EvidenceItem[n].snippet`.
