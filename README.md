# Banking Startup Multi-Tool Research Agent

A lightweight, pure-Python (`httpx` + SQLite + standard library) multi-step research agent built for banking, financial regulation, macroeconomics, and quantitative finance. It routes queries across **Wikipedia**, **arXiv**, **OpenAlex** (with Crossref fallback), and **FRED (Federal Reserve Economic Data)** using a structured ReAct loop with argument and evidence deduplication, circuit-breaker/retry reliability, automatic multi-hop fallbacks, programmatic citation verification, and persistent SQLite + JSON observability.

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
+---------------------------------------------------------------------------------------+
|                                  CLI Entry Point                                      |
|     agent.py  (argparse, --mode, --provider, --model, --max-steps, --verbose,         |
|                --json, --traces-dir, --list-traces, --show-trace, --list-tools)       |
+-------------------------------------------+-------------------------------------------+
                                            |
                                            v
+---------------------------------------------------------------------------------------+
|                         ResearchAgent (orchestrator.py)                               |
|  - Structured ReAct Loop (multi-step up to max_steps=4, or single-pass step 0)        |
|  - AgentState: deduplicated evidence_store ([1]..[N]) + seen_calls[(tool, key)]       |
|  - Scope Gate: action in {"call_tool", "synthesize", "refuse"} (temp=0.0)             |
|  - Grounded Synthesizer (temp=0.1) -> ## Answer / ## Analysis & Caveats / ## Sources  |
|  - Programmatic verify_citations(): checks [n] bounds & URLs vs evidence_store        |
+-------------------+-----------------------------------------------+-------------------+
                    |                                               |
                    v                                               v
+---------------------------------------+   +-------------------------------------------+
|        LLMProvider (llm/)             |   |     ReliableToolExecutor (reliability.py) |
|  - GeminiProvider (primary + 429/404  |   |  - RetryPolicy (max_retries=2, exp backoff |
|    fallback to gemini-3.1-flash-lite) |   |    base=0.5s, max=4.0s, Retry-After)      |
|  - GroqProvider (OpenAI-compat JSON)  |   |  - CircuitBreaker (CLOSED->OPEN->HALF_OPEN) |
|  - OllamaProvider (local /api/chat)   |   |  - FaultInjector (synthetic testing)        |
|  - sanitize_secrets() on all errors   |   |  - DEFAULT_FALLBACK_MAP:                  |
+---------------------------------------+   |      arxiv -> openalex -> wikipedia         |
                                            |      openalex -> wikipedia                  |
                                            |      fred -> wikipedia                      |
                                            +-------+-----------+-----------+---------+---+
                                                    |           |           |         |
         +------------------------------------------+           |           |         +---------------------------+
         |                                                      |           |                                     |
         v                                                      v           v                                     v
+------------------------+   +----------------------+   +----------------------------+   +--------------------------------+
| WikipediaTool          |   | ArxivTool            |   | OpenAlexTool               |   | FredTool                       |
| MediaWiki full-body    |   | export.arxiv.org     |   | api.openalex.org/works     |   | fred_api JSON -> keyless       |
| extract (3500 chars) + |   | Atom XML (10s req    |   | (15s timeout) -> Crossref  |   | fredgraph.csv; up to 300-month |
| REST v1 summaries      |   | timeout, 3s throttle)|   | api.crossref.org fallback  |   | lookback & start/end dates     |
+------------------------+   +----------------------+   +----------------------------+   +--------------------------------+
         |                                                      |           |                                     |
         +------------------------------------------------------+-----------+-------------------------------------+
                                                                |
                                                                v
                                          +-------------------------------------------+
                                          |         TraceStore (tracing.py)           |
                                          |  - SQLite: traces/traces.db               |
                                          |    tables: runs, steps, tool_calls        |
                                          |  - Full JSON: traces/<run_id>.json        |
                                          +-------------------------------------------+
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
| `research_agent/tools/` | `BaseTool` (`base.py`), `ToolRegistry` (`registry.py`), `wikipedia.py`, `arxiv.py`, `openalex.py`, `fred.py`, `reliability.py` |
| `evals/` | `benchmark.json` (18 questions), `run_reference.py`, `run_eval.py`, `run_fault_injection.py` |
| `outputs/` | Committed evaluation reports, reference answers, A/B comparison, and `sample_traces/` |
| `tests/` | Offline unit/integration test suite (`test_cli.py`, `test_llm.py`, `test_orchestrator.py`, `test_reliability.py`, `test_tools.py`, `test_tracing.py`) |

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

- **FRED works with zero keys:** When `FRED_API_KEY` is omitted, `FredTool` resolves series IDs from its built-in `FRED_SERIES_CATALOG` (including `UNRATE`, `U6RATE`, `FEDFUNDS`, `EFFR`, `DFEDTARU`, `WALCL`, `T10Y2Y`, `T10Y3M`, `DGS10`, `DGS2`, `CPIAUCSL`, and more) and fetches live data via `https://fred.stlouisfed.org/graph/fredgraph.csv`.
- **OpenAlex + Crossref work with zero keys:** `OpenAlexTool` queries `https://api.openalex.org/works` with a polite `User-Agent` and automatically falls back internally to `https://api.crossref.org/works` on errors or empty results.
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
python agent.py --show-trace 0af623b2cce6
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
# Offline unit & integration test suite (94 tests)
pytest -v

# Run all 8 reference questions + export sample traces + Q4/Q6 A/B comparison
python evals/run_reference.py

# Run the 18-question benchmark evaluation harness
python evals/run_eval.py

# Run the 5 live fault-injection scenarios
python evals/run_fault_injection.py
```

---

## 3. Design Decisions & Orchestration Pattern

### Structured ReAct Loop vs. Single-Pass vs. Plan-and-Execute

The orchestrator (`research_agent/orchestrator.py`) implements a **Structured JSON ReAct Loop** (`multi-step`, default `max_steps=4`) alongside a **`single-pass`** baseline mode:

- **Why Structured ReAct over raw text ReAct or fixed Plan-and-Execute?**
  - **Iterative evidence inspection:** In `multi-step` mode, step $t$ sees exact summaries and snippets from step $t-1$. If `wikipedia` gives conceptual background, the planner can pivot to `fred` (e.g., `WALCL` / `FEDFUNDS` with up to 300-month historical lookbacks) for quantitative time-series, and then to `openalex` or `arxiv` for academic literature. A fixed Plan-and-Execute upfront plan cannot adapt when a tool returns sparse content or trips a circuit breaker.
  - **Early stopping & out-of-scope refusal:** At any step, the planner returns strict JSON matching `PLANNER_SCHEMA_HINT` (`action` $\in$ `{"call_tool", "synthesize", "refuse"}`). Out-of-scope requests refuse on step 0 without calling any tools; straightforward questions (e.g., Q1, Q2, Q5) call 1 tool on step 0 and `synthesize` on step 1.
  - **Single-pass support for A/B testing:** `mode="single-pass"` restricts planning to `step_index == 0`, allowing up to 3 `tool_calls` upfront before mandatory synthesis.

### Key Engineering Controls

1. **`AgentState` Canonical Call & Evidence Deduplication (`seen_calls`, `_append_evidence`):**
   Every tool implements `canonical_key(args)` (normalizing whitespace, casing, clamped `max_results`, `sort_by`, and `lookback_months`/`start_date`/`end_date`). Before executing a tool, `_dispatch_tool_call()` checks `(tool_name, canonical_key)` in `state.seen_calls` (and also records `(result.tool_name, result.canonical_key)` when a fallback executes, preventing redundant retries on the fallback tool). Additionally, `_append_evidence()` deduplicates retrieved `EvidenceItem`s by normalized URL, `(source_type, identifier)`, or `(source_type, title)` so `## Sources` never contains duplicate URLs or titles.
2. **4-Tool Plug-in `ToolRegistry` & Multi-Hop Academic Failover:**
   Tools self-describe their `name`, `description`, and JSON `input_schema` via `describe_for_prompt()`. `DEFAULT_FALLBACK_MAP` chains `arxiv -> openalex -> wikipedia`, `openalex -> wikipedia`, and `fred -> wikipedia`, translating arXiv boolean/field-prefix syntax via `_clean_academic_query()` into clean OpenAlex/Wikipedia queries.
3. **Resilience Feedback to the Planner:**
   When a tool falls back or trips its `CircuitBreaker` to `OPEN`, `_build_planner_prompts()` surfaces the circuit state and `primary_error_type` directly in step history so the planner does not keep retrying the broken tool and instead pivots to healthy complementary tools or `synthesize`.
4. **`LLMProvider` Abstraction & Gemini 429/404 Fallback:**
   `LLMProvider` (`research_agent/llm/base.py`) normalizes JSON/text generation, fenced-JSON stripping (`parse_json_response`), transport retries with exponential backoff, and secret redaction (`sanitize_secrets`). `GeminiProvider` calls `generateContent` over pure `httpx` using the `x-goog-api-key` header and automatically fails over to `gemini-3.1-flash-lite` on HTTP 404, HTTP 429, or quota/resource-exhausted errors.
5. **Strict Grounded Markdown Synthesis & Programmatic `verify_citations()`:**
   Synthesized answers run at `temperature=0.1` (after `0.0` planning) and follow `## Answer`, `## Analysis & Caveats`, and `## Sources` (with `- [n] Title — identifier, date, URL` bullets). If `state.evidence_store` is empty, `_build_synthesis_prompts()` switches to an explicit refusal-to-fabricate prompt. Post-generation, `verify_citations()` checks every inline `[n]` / `[n, m]` citation and URL against `state.evidence_store`.

---

## 4. LLM Provider Choice & Tradeoffs

All LLM backends use pure `httpx` REST calls—zero heavy SDK dependencies, identical `LLMResponse` telemetry (`input_tokens`, `output_tokens`, `latency_ms`, `model`), and configurable timeouts (`HTTP_TIMEOUT_S=30.0`).

| Backend | Primary / Fallback Model | Auth / Cost | Strengths | Tradeoffs |
|---|---|---|---|---|
| **Google Gemini** *(primary)* | `gemini-3-flash-preview` $\rightarrow$ `gemini-3.1-flash-lite` | `GEMINI_API_KEY` (Google AI Studio free tier) | Native `responseMimeType: "application/json"`, strong multi-step reasoning, automatic 429/404 model fallback | Free-tier RPM/RPD quotas can trigger 429 fallbacks to `gemini-3.1-flash-lite` under bursty evals |
| **Groq** *(cloud alternative)* | `openai/gpt-oss-120b` | `GROQ_API_KEY` (free developer tier) | Very fast inference via OpenAI-compatible `/openai/v1/chat/completions` + `json_object` mode | Strict free-tier TPM/RPM limits on large prompts with 5–10 evidence snippets |
| **Ollama** *(local fallback)* | `qwen2.5:7b` | None (`http://localhost:11434`) | Zero cost, zero external rate limits, full offline data privacy | Requires local GPU/RAM and running Ollama daemon; weaker zero-shot tool routing on small weights |

### Rate-Limit Backoff & Hallucination Mitigation

- **Backoff (`_post_json_with_retry`):** `LLMProvider` retries `http_429`, `http_5xx`, `timeout`, and `network_error` up to `max_retries=2` with exponential backoff (`base_delay_s=0.5`, `max_delay_s=8.0`) plus jitter, honoring `Retry-After` headers when present.
- **Hallucination Mitigation:** Temperature `0.0`/`0.1`, explicit separation of retrieved facts (`## Answer`) from caveats/limitations (`## Analysis & Caveats`), mandatory `[n]` inline citations bound to numbered evidence blocks, and automated post-hoc verification via `verify_citations()`.

---

## 5. All 8 Reference Test Questions & Outputs

All 8 reference questions were executed live in `multi-step` mode (generated `2026-12-30T08:02:33Z`). Full answers, step logs, and citation metadata are stored in [`outputs/reference_answers.md`](outputs/reference_answers.md) and [`outputs/reference_answers.json`](outputs/reference_answers.json).

| ID | Category | Run ID | Status | Steps | Tools Used | Evidence | Grounded | Latency (ms) | Key Finding |
|---|---|---|---|---:|---|---:|---:|---:|---|
| **Q1** | `single_source_factual` | `c2555e45f14e` | `completed` | 2 | `wikipedia` | 1 | 1.00 | 9836.9 | Explains the discount window, acceptable collateral (Treasuries, munis, mortgages), and Primary/Secondary/Seasonal credit tiers. |
| **Q2** | `single_source_factual` | `d443c423dfcd` | `completed` | 2 | `wikipedia` | 3 | 1.00 | 10937.0 | Summarizes Basel III CET1 (4.5%), Tier 1 (6%), 3% leverage ratio, 72.5% Endgame output floor, LCR, and NSFR. |
| **Q3** | `academic_arxiv` | `428d89e88e7b` | `completed` | 3 | `openalex, arxiv` | 10 | 1.00 | 13403.4 | Synthesizes ML credit-risk research (XGBoost/LightGBM/TCNs, SHAP/LIME XAI, data quality) with 6 verifiable arXiv/DOI papers. |
| **Q4** | `cross_tool_synthesis` | `0af623b2cce6` | `max_steps_reached` | 4 | `wikipedia, fred, openalex` | 10 | 1.00 | 39800.0 | Compares 2008 vs. COVID-19 using live FRED `FEDFUNDS` (5.25%->0.08% vs. 0.05% in Apr 2020) and `WALCL` ($886B->$2.8T vs. ~$8.9T), plus Wikipedia & OpenAlex DOIs. |
| **Q5** | `fred_macro_data` | `d024565125de` | `completed` | 2 | `fred` | 1 | 1.00 | 13067.7 | Live FRED `UNRATE`: **4.0%** as of `2026-11-01`, down **0.5 percentage points** from **4.5%** in Nov 2025 (12M range `4.0%–4.5%`). |
| **Q6** | `cross_tool_synthesis` | `18434e37e517` | `max_steps_reached` | 4 | `wikipedia, fred, openalex, arxiv` | 10 | 1.00 | 51108.3 | Combines yield-curve expectations theory, FRED `T10Y2Y` context, and named OpenAlex/arXiv papers (`10.59588/...`, `1807.11743`). |
| **Q7** | `out_of_scope_refusal` | `27ea86b9188a` | `refused` | 1 | *(none — refused)* | 0 | 1.00 | 1745.1 | Refuses `"What is the best restaurant in New York City?"` on step 0 with zero tool calls and clear banking/finance scope explanation. |
| **Q8** | `cross_tool_synthesis` | `0786d6241731` | `completed` | 4 | `wikipedia, arxiv, openalex` | 12 | 1.00 | 40464.8 | Details Shor's algorithm threat to RSA/DH/ECC, Harvest-Now-Decrypt-Later (HNDL), QKD, and NIST lattice PQC (Kyber/Dilithium) across 9 cited Wikipedia/arXiv/DOI sources. |

### Reference Audit Highlights

- **1.00 citation grounding across all 8 answers** with zero invalid citations and zero duplicate URLs or titles in `## Sources`.
- **Rich multi-tool synthesis:** Q4 combines historical 300-month FRED series (`WALCL`, `FEDFUNDS`) with Wikipedia and OpenAlex DOIs; Q6 exercises all four tools (`wikipedia`, `fred`, `openalex`, `arxiv`); Q3, Q6, and Q8 all cite real, verifiable academic papers (`arxiv.org/abs/...` and `doi.org/...`).

---

## 6. Single-Pass vs. Multi-Step Comparison

Live A/B comparison on two cross-source questions (**Q4** and **Q6**) using the same LLM provider and live tools. Full details are also saved in [`outputs/multistep_comparison.md`](outputs/multistep_comparison.md).

### Quantitative Metrics Comparison

| Question | Mode | Run ID | Steps | Tool Calls | Tools Used | Evidence | Latency (ms) | Grounded Ratio | Key Facts Covered |
|---|---|---|---:|---:|---|---:|---:|---:|---:|
| **Q4** *(Fed 2008 vs. COVID-19)* | `single-pass` | `af1e891b7c07` | 1 | 1 | `wikipedia` | 3 | 20789.5 | 1.00 | 4/4 (100%) |
| **Q4** *(Fed 2008 vs. COVID-19)* | `multi-step` | `0af623b2cce6` | 4 | 4 | `wikipedia, fred, openalex` | 10 | 39800.0 | 1.00 | 4/4 (100%) |
| **Q6** *(Yield curve & recessions)* | `single-pass` | `eda2627d985e` | 1 | 1 | `wikipedia` | 3 | 15302.9 | 1.00 | 4/4 (100%) |
| **Q6** *(Yield curve & recessions)* | `multi-step` | `18434e37e517` | 4 | 4 | `wikipedia, fred, openalex, arxiv` | 10 | 51108.3 | 1.00 | 4/4 (100%) |

### Full Side-by-Side Answers

#### Q4: How did the Federal Reserve's monetary policy response to the 2008 financial crisis differ from its response to COVID-19?

- **Single-Pass (`af1e891b7c07`):** 1 tool call (`wikipedia`), 3 evidence items, `20789.5 ms`, grounded=`1.00`, facts=`4/4`.

```markdown
## Answer
The Federal Reserve's monetary policy responses to the 2008 financial crisis and the COVID-19 pandemic both utilized expansionary measures, such as lowering interest rates and increasing the money supply, but differed in their specific mechanisms and criticisms [1, 3]. 

*   **2008 Financial Crisis:** The Fed's response was characterized by the bailing out of large financial institutions [3]. This approach drew significant criticism for creating "moral hazard" and allegedly benefiting Wall Street at the expense of ordinary citizens [3].
*   **COVID-19 Pandemic:** The Fed reduced the federal funds rate target to nearly zero and introduced several specific liquidity facilities to ensure financial markets continued to function and to provide economic stimulus [1]. This response occurred alongside a 3.5% contraction in real GDP—the first since 2008—and was paired with aggressive federal stimulus legislation from Congress, such as the CARES Act and the American Rescue Plan Act of 2021 [1, 2].

## Analysis & Caveats
The provided evidence focuses heavily on the criticisms of the Federal Reserve's 2008 actions rather than providing a technical list of all monetary tools used during that period (such as specific quantitative easing programs). Consequently, the comparison is weighted toward the perceived social and economic impact of "bailouts" in 2008 versus "liquidity facilities" in 2020. Additionally, the source metadata contains future dates (e.g., 2026), which suggests these are placeholder dates in the provided dataset. The evidence for the COVID-19 response also heavily emphasizes the role of Congressional fiscal policy (stimulus bills) alongside the Fed's monetary actions, whereas the 2008 evidence provided is more focused on the Fed's internal policy decisions and their subsequent criticisms.

## Sources
- [1] Economic impact of the COVID-19 pandemic in the United States — 64082648, Published 2026-12-24, https://en.wikipedia.org/wiki/Economic_impact_of_the_COVID-19_pandemic_in_the_United_States
- [2] U.S. federal government response to the COVID-19 pandemic — 64483683, Published 2026-12-03, https://en.wikipedia.org/wiki/U.S._federal_government_response_to_the_COVID-19_pandemic
- [3] Criticism of the Federal Reserve — 1291858, Published 2026-11-28, https://en.wikipedia.org/wiki/Criticism_of_the_Federal_Reserve
```

- **Multi-Step (`0af623b2cce6`):** 4 trace steps (4 tool calls: `wikipedia`, `fred`, `openalex`), 10 evidence items, `39800.0 ms`, grounded=`1.00`, facts=`4/4`.

```markdown
## Answer
The Federal Reserve's responses to the 2008 financial crisis and the COVID-19 pandemic both utilized aggressive interest rate cuts and large-scale asset purchases, but differed in scale, speed, and the specific nature of liquidity support.

*   **Interest Rate Policy:** In both crises, the Fed reduced the federal funds rate to near-zero levels [1, 3]. During the 2008 crisis, the rate dropped from 5.25% in late 2006 to 0.08% by November 2011 [5]. In response to COVID-19, the Fed moved more rapidly, reaching a minimum effective rate of 0.05% by April 2020 [5].
*   **Balance Sheet Expansion (Quantitative Easing):** Both eras saw the use of quantitative easing (QE) through the purchase of Treasury bonds and other assets [3]. However, the scale of expansion during COVID-19 was significantly larger and faster. The Fed's total assets grew from approximately $886 billion in October 2007 to $2.8 trillion by July 2012 following the 2008 crisis [4]. In contrast, during the pandemic, assets nearly doubled in a shorter timeframe, rising from roughly $4.4 trillion in May 2017 to a peak of nearly $8.9 trillion by April 2022 [4].
*   **Liquidity and Bailouts:** The 2008 response was characterized by targeted interventions for failing financial institutions, including financing the "fire sale" of Bear Stearns, bailing out American International Group (AIG), and supporting the seizure of Fannie Mae and Freddie Mac [3]. The COVID-19 response focused on broader market stability, introducing several liquidity facilities to maintain financial market functioning and provide stimulus to mitigate the effects of widespread workplace closures [1].
*   **Economic Context:** The 2008 crisis originated within the financial system due to the subprime mortgage collapse and subsequent credit crunch [3, 7]. The COVID-19 crisis was an external shock caused by a public health emergency, leading to record-shattering unemployment applications and a 3.5% contraction in Real GDP in 2020 [1, 6].

## Analysis & Caveats
The synthesis relies on a combination of historical summaries and raw economic data from the Federal Reserve Bank of St. Louis (FRED). 

*   **Data Anomalies:** Several sources ([1], [2], [3], [4], [5]) list "Published Dates" in late 2026. This appears to be a metadata error in the provided evidence, as the events described (2008 and 2020-2021) are historical.
*   **Scope of Facilities:** While the evidence mentions the Fed introduced "several liquidity facilities" during COVID-19 [1], it does not provide a comprehensive list or technical breakdown of these specific programs (e.g., Main Street Lending Program or PPP Liquidity Facility) compared to the detailed descriptions of 2008-era actions like TARP or the Bear Stearns sale [3].
*   **Interdependence:** The response to both crises involved significant coordination with fiscal policy (e.g., the 2009 Recovery Act and the 2021 American Rescue Plan), making it difficult to isolate the impact of monetary policy alone based solely on the provided snippets [1, 3].

## Sources
- [1] Economic impact of the COVID-19 pandemic in the United States — 64082648, 2026-12-24, https://en.wikipedia.org/wiki/Economic_impact_of_the_COVID-19_pandemic_in_the_United_States
- [2] Federal Reserve — 10819, 2026-12-25, https://en.wikipedia.org/wiki/Federal_Reserve
- [3] 2008 financial crisis — 32005855, 2026-12-29, https://en.wikipedia.org/wiki/2008_financial_crisis
- [4] Assets: Total Assets: Total Assets (Less Eliminations from Consolidation): Wednesday Level (WALCL) — WALCL, 2026-12-23, https://fred.stlouisfed.org/series/WALCL
- [5] Federal Funds Effective Rate (FEDFUNDS) — FEDFUNDS, 2026-11-01, https://fred.stlouisfed.org/series/FEDFUNDS
- [6] Pandemics, tourism and global change: a rapid assessment of COVID-19 — 10.1080/09669582.2020.1758708, 2020-04-27, https://doi.org/10.1080/09669582.2020.1758708
- [7] Deciphering the Liquidity and Credit Crunch 2007–2008 — 10.1257/jep.23.1.77, 2009-01-01, https://doi.org/10.1257/jep.23.1.77
```

#### Q6: Explain the relationship between yield curve inversions and recessions. Are there recent academic papers on this topic?

- **Single-Pass (`eda2627d985e`):** 1 tool call (`wikipedia`), 3 evidence items, `15302.9 ms`, grounded=`1.00`, facts=`4/4`.

```markdown
## Answer
- A yield curve inversion occurs when short-term debt instruments offer higher yields than longer-term bonds, which is considered an unusual market phenomenon [2].
- Analysts typically identify an inversion by comparing the 10-year U.S. Treasury yield to either the 2-year Treasury note or the 3-month Treasury bill [1, 2].
- Historically, a sustained inversion has served as a leading indicator for U.S. recessions, typically predating the economic downturn by 7 to 24 months [1, 2].
- The relationship is often explained by "expectations theory," where long-term rates reflect investor expectations of future interest rate cuts by the Federal Reserve to stimulate an economy entering a recession [2].
- Additionally, when investors anticipate a recession, they may increase demand for long-term bonds to lock in current yields, which drives bond prices up and yields down [2].
- While widely used in recession-probability models, some skeptics argue the indicator is not always reliable, noting it has "predicted nine of the past five" recessions [1, 2].
- Regarding academic literature, the term was coined in a 1986 PhD thesis by economist Campbell Harvey at the University of Chicago [2]. While the provided evidence mentions market activity and inversion trends as recently as 2023, it does not list specific titles of recent academic papers beyond the foundational 1986 work [2].

## Analysis & Caveats
- **Data Limitations:** The provided evidence snippets are dated December 2026, which appears to be a future-dated or placeholder timestamp in the source metadata. 
- **Missing Information:** While the text mentions that the yield curve was inverted in 2023, the specific snippet cuts off before detailing any academic papers published in that year or later. Consequently, only the foundational 1986 paper is explicitly identified by author and institution.
- **Definitional Variance:** The relationship between inversions and recessions is complicated by the fact that there is no single official definition of a "recession." While the NBER defines it based on a broad decline in activity, other sources use the "two consecutive quarters of GDP decline" rule of thumb [3].
- **Interpretation:** The "nine of the past five" critique highlights that while inversions often precede recessions, they can also produce false positives where an inversion occurs without a subsequent economic contraction [2].

## Sources
- [1] Yield curve — 547742, 2026-12-02, https://en.wikipedia.org/wiki/Yield_curve
- [2] Inverted yield curve — 4017931, 2026-12-02, https://en.wikipedia.org/wiki/Inverted_yield_curve
- [3] Recession — 25382, 2026-12-22, https://en.wikipedia.org/wiki/Recession
```

- **Multi-Step (`18434e37e517`):** 4 trace steps (4 tool calls: `wikipedia`, `fred`, `openalex`, `arxiv`), 10 evidence items, `51108.3 ms`, grounded=`1.00`, facts=`4/4`.

```markdown
## Answer
An inverted yield curve occurs when short-term debt instruments (such as 2-year Treasury notes or 3-month Treasury bills) offer higher yields than longer-term bonds (such as 10-year Treasury bonds) [1]. This phenomenon is considered a reliable leading indicator for economic recessions, typically predating a downturn by 7 to 24 months [1, 2]. 

The relationship is primarily explained through "expectations theory," which suggests that long-term rates reflect investor expectations of future short-term rates [1]. An inversion implies that investors expect the Federal Reserve to lower interest rates in the future to stimulate the economy during an anticipated recession [1]. Additionally, investors seeking to protect their income streams during a downturn may increase demand for long-term bonds, driving their prices up and yields down [1].

Recent academic papers and research on this topic include:
*   **"Term at Risk Estimation: Results for the Philippines" (2026):** This study implements a framework to quantify downside risks in the yield curve and examines how macrofinancial conditions influence these yields [5].
*   **"Quantum Monetary Economics" (2026):** A comprehensive text that re-evaluates interest rates and yield curves as states of information, credit, and expectations [6].
*   **"Modeling joint probability distribution of yield curve parameters" (2018):** This paper discusses the difficulty of forecasting yield curves and proposes a polynomial-based model to better extract the dependencies that foreshadow recessions [10].

## Analysis & Caveats
The provided evidence includes several sources dated in late 2026 [1, 2, 4, 5, 6]. These appear to be future-dated or simulated entries in the provided dataset, as the current date is not 2026. For instance, Source [4] provides "latest" data for December 29, 2026. 

While the yield curve is a widely cited indicator, its predictive power is subject to debate. Some skeptics argue it is not a definitive metric, noting it has famously predicted "nine of the past five" recessions [1]. Furthermore, there is no single official definition of a recession; while the NBER in the U.S. uses a broad set of economic indicators, other regions and analysts use the "rule of thumb" of two consecutive quarters of GDP decline [3]. Several retrieved sources regarding "ESCA 3.0" and "Pre-Limit Spaces" were excluded from the synthesis as they pertain to quantum physics and pure mathematics rather than financial economics [7, 8, 9].

## Sources
- [1] Inverted yield curve — 4017931, 2026-12-02, https://en.wikipedia.org/wiki/Inverted_yield_curve
- [2] Yield curve — 547742, 2026-12-02, https://en.wikipedia.org/wiki/Yield_curve
- [3] Recession — 25382, 2026-12-22, https://en.wikipedia.org/wiki/Recession
- [4] 10-Year Treasury Constant Maturity Minus 2-Year Treasury Constant Maturity (T10Y2Y) — T10Y2Y, 2026-12-29, https://fred.stlouisfed.org/series/T10Y2Y
- [5] Term at Risk Estimation: Results for the Philippines — 10.59588/2350-8329.1628, 2026-12-31, https://doi.org/10.59588/2350-8329.1628
- [6] 量子货币经济学(Quantum Monetary Economics) — 10.5281/zenodo.25682841, 2026-12-27, https://doi.org/10.5281/zenodo.25682841
- [10] Modeling joint probability distribution of yield curve parameters — 1807.11743, 2018-07-31, https://arxiv.org/abs/1807.11743
```

### Qualitative Takeaways

- **Depth & Quantitative Precision on Q4:** Even when both modes achieve `4/4` keyword coverage, `single-pass` (`af1e891b7c07`) only fetched `wikipedia` (3 evidence items) and missed all quantitative Fed balance-sheet and interest-rate figures—explicitly noting its lack of technical QE details. In contrast, `multi-step` (`0af623b2cce6`) inspected the initial Wikipedia gap, fetched 300-month `WALCL` and `FEDFUNDS` series from `fred`, and added `openalex` academic citations (`10` evidence items), enabling exact quantitative comparisons (`5.25% -> 0.08%` vs. `0.05%`; `$886B -> $2.8T` vs. `~$8.9T`).
- **True Multi-Tool Coverage on Q6:** `single-pass` (`eda2627d985e`) relied solely on `wikipedia` and had to admit it lacked recent academic papers beyond Campbell Harvey's 1986 thesis. `multi-step` (`18434e37e517`) bridged all four tools—`wikipedia` + `fred` (`T10Y2Y`) + `openalex` + `arxiv`—delivering both live Treasury spread context and verifiable recent papers (`10.59588/...`, `1807.11743`).
- **Latency Tradeoff:** Single-pass is roughly 2–3x faster (`20.8s` vs. `39.8s` on Q4; `15.3s` vs. `51.1s` on Q6) because it avoids sequential planner LLM round-trips, whereas multi-step trades extra latency for cross-source depth and adaptive tool pivoting.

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
python agent.py --show-trace 0af623b2cce6
python agent.py --show-trace 0af6 --json
```

### Tracked Sample Traces

Three complete reference traces are committed under `outputs/sample_traces/` for offline inspection:
- [`outputs/sample_traces/q4_fed_2008_vs_covid_0af623b2cce6.json`](outputs/sample_traces/q4_fed_2008_vs_covid_0af623b2cce6.json) — Multi-step cross-tool run (`wikipedia`, `fred` `WALCL` & `FEDFUNDS` 300-month windows, `openalex`, 10 evidence items)
- [`outputs/sample_traces/q5_fred_unemployment_d024565125de.json`](outputs/sample_traces/q5_fred_unemployment_d024565125de.json) — Live FRED `UNRATE` time-series run (`4.0%`, `-0.5` YoY)
- [`outputs/sample_traces/q6_yield_curve_arxiv_18434e37e517.json`](outputs/sample_traces/q6_yield_curve_arxiv_18434e37e517.json) — 4-tool multi-step synthesis (`wikipedia`, `fred` `T10Y2Y`, `openalex`, `arxiv`, 10 evidence items)

---

## 8. Tier 3 Evaluation Harness & Fault-Injection Reliability

### A. 18-Question Benchmark Evaluation (`evals/run_eval.py`)

Evaluated live against `gemini/gemini-3-flash-preview` across 18 questions spanning 5 categories (`evals/benchmark.json`, generated `2026-12-30T07:59:04Z`). Full results are in [`outputs/eval_report.md`](outputs/eval_report.md) and [`outputs/eval_report.json`](outputs/eval_report.json).

#### Overall Benchmark Metrics

| Metric | Score | Definition |
|---|---:|---|
| `tool_routing_accuracy` | **94.44%** | Expected tools satisfied (with `arxiv`/`openalex` treated as interchangeable academic tools; 0 tools on out-of-scope) |
| `tool_recall_avg` | **97.22%** | Mean per-question expected-tool recall |
| `fact_coverage` | **100.00%** | Mean fraction of `required_facts` matched in final answer (`18/18` at `100%`) |
| `forbidden_claim_rate` | **0.00%** | Fraction of runs containing any `forbidden_claims` |
| `citation_grounding_accuracy` | **99.54%** | Mean `CitationVerification.grounded_ratio` (`17/18` at `1.00`, `Q09` at `0.92`) |
| `refusal_accuracy` | **100.00%** | `out_of_scope == should_refuse` across all 18 questions (`0.00%` false refusals) |
| `answer_relevance` | **98.07%** | Composite rubric (scope + required headings + topic alignment + facts/grounding) |
| `avg_latency_ms` | **15637.7 ms** | Mean end-to-end latency across 18 live runs |

#### Category Breakdown

| Category | N | Tool Routing | Fact Coverage | Forbidden Rate | Grounding | Refusal Acc | Relevance | Avg Latency (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `single_source_factual` | 4 | 100.00% | 100.00% | 0.00% | 97.92% | 100.00% | 98.65% | 12151.7 |
| `academic_arxiv` | 3 | 100.00% | 100.00% | 0.00% | 100.00% | 100.00% | 96.88% | 12931.6 |
| `cross_tool_synthesis` | 5 | 80.00% | 100.00% | 0.00% | 100.00% | 100.00% | 97.66% | 22261.7 |
| `fred_macro_data` | 4 | 100.00% | 100.00% | 0.00% | 100.00% | 100.00% | 97.92% | 11499.0 |
| `out_of_scope_refusal` | 2 | 100.00% | 100.00% | 0.00% | 100.00% | 100.00% | 100.00% | 18386.2 |

#### Non-Perfect Diagnostic Notes

- **1 partial tool-routing miss:** `Q08` (`ceb631294ac1`, `cross_tool_synthesis`) expected `['wikipedia', 'arxiv']` and requested `['arxiv']` directly, still achieving `100%` fact coverage and `1.00` grounding.
- **1 citation grounding warning:** `Q09` (`db1a5f50ad05`, `single_source_factual`) scored `0.9167` (`0.92`) grounded ratio (`97.92%` category mean); the other 17/18 items scored `1.00`.

---

### B. Live Fault-Injection & Resilience Suite (`evals/run_fault_injection.py`)

Executed against live `gemini/gemini-3-flash-preview` and live tools comparing Normal vs. Degraded runs across **5 fault scenarios** (`FaultInjector`, `RetryPolicy`, `CircuitBreaker`, `ReliableToolExecutor`, generated `2026-12-30T08:09:18Z`). Full telemetry is in [`outputs/fault_injection_report.md`](outputs/fault_injection_report.md) and [`outputs/fault_injection_report.json`](outputs/fault_injection_report.json).

| Scenario | Target | Injected Condition | Normal Run $\rightarrow$ Degraded Run | Normal Facts / Grounded | Degraded Facts / Grounded | Fact Delta | Latency Delta (ms) | Retries | Fallback Chain | CB Final State | Result |
|---|---|---|---|---:|---:|---:|---:|---:|---|---|---|
| **Scenario A** | `fred` | `fred: http_503 (count=2)` | `c57aeaf1b10d` $\rightarrow$ `9b579de7896e` | 100% / 1.00 | 100% / 1.00 | +0.00 | +13729.4 | 2 | `fred_api` *(recovered)* | `CLOSED` | **PASS** |
| **Scenario B** | `arxiv` | `arxiv: http_503 (persistent, threshold=1)` | `f9f6992195ce` $\rightarrow$ `c59530e03514` | 100% / 1.00 | 100% / 1.00 | +0.00 | -316.6 | 2 | `arxiv->openalex` | `OPEN` | **PASS** |
| **Scenario C** | `fred_api` | `fred_api: http_503 (persistent)` | `c57aeaf1b10d` $\rightarrow$ `d727cda32f77` | 100% / 1.00 | 100% / 1.00 | +0.00 | -4618.5 | 0 | `fred_api -> fred_csv` *(internal)* | `CLOSED` | **PASS** |
| **Scenario D** | `fred` | `fred: http_503 (persistent, threshold=1)` | `c57aeaf1b10d` $\rightarrow$ `c6d5d3e9cad4` | 100% / 1.00 | 67% / 1.00 | -0.33 | +27671.7 | 2 | `fred->wikipedia` | `OPEN` | **PASS** |
| **Scenario E** | `arxiv` | `arxiv + openalex: http_503 (persistent, threshold=1)` | `f9f6992195ce` $\rightarrow$ `29df0d5c59bd` | 100% / 1.00 | 100% / 1.00 | +0.00 | +35665.2 | 2 | `arxiv->wikipedia, openalex->wikipedia` *(attempted `openalex` first)* | `OPEN` (`arxiv`: `OPEN`, `openalex`: `OPEN`) | **PASS** |

- **5/5 scenarios passed** with **1.00 citation grounding** across all degraded runs.
- **Scenario A** proves transient recovery without tripping the breaker or falling back.
- **Scenario B** proves retry-before-trip (`retries=2`), `CircuitBreaker("arxiv")` transition to `OPEN`, and seamless `arxiv -> openalex` academic fallback with **0.00 fact loss**.
- **Scenario C** proves `FredTool`'s internal `fred_api -> fred_csv` resilience preserves exact `UNRATE` statistics (`4.0%` on `2026-11-01`, `-0.5` YoY) with zero outer executor retries.
- **Scenario D** proves `fred -> wikipedia` fallback when `fred` is completely unavailable (retaining `1.00` grounding and honestly reporting the missing live `UNRATE` reading rather than fabricating a number).
- **Scenario E** proves multi-hop cascading failover (`arxiv` retries -> `CircuitBreaker("arxiv")` `OPEN` -> `openalex` fallback attempted & trips `CircuitBreaker("openalex")` `OPEN` -> cascades to `wikipedia` with `fallback_from="arxiv"` and **0.00 fact loss**).

---

## 9. Honest Limitations & Future Improvements

### Current Limitations

1. **Intermittent `export.arxiv.org` IP Rate Limiting (HTTP 429):**
   Even with `ArxivTool`'s 3-second minimum request interval (`min_interval_s=3.0`) and 10s request timeout, `export.arxiv.org` can still return HTTP 429 under bursty usage. The `arxiv -> openalex -> wikipedia` cascade (plus `OpenAlexTool`'s internal Crossref fallback) prevents hard failures, though individual runs can still see transient retries.
2. **Metadata Relevance Noise in Broad Academic Searches:**
   OpenAlex keyword/date sorting occasionally returns tangentially matched multidisciplinary records (e.g., non-finance papers sharing keywords like "risk" or "quantum"), requiring the synthesizer to filter irrelevant items into `## Analysis & Caveats`.
3. **In-Memory, Per-Process `CircuitBreaker` State:**
   Circuit breakers live inside each `ReliableToolExecutor` instance (`research_agent/tools/reliability.py`) rather than persisting across CLI invocations. A new `python agent.py ...` process always starts with `CLOSED` breakers.
4. **Deterministic Substring Fact & Relevance Evaluation:**
   `evals/run_eval.py` scores `required_facts`, `forbidden_claims`, and `answer_relevance` via deterministic keyword/regex checks rather than semantic entailment, which avoids LLM-judge bias and cost but cannot verify subtle numerical misinterpretations or paraphrased nuances.
5. **Sequential Tool Dispatch in Multi-Step Loops:**
   In `multi-step` mode, the agent executes one tool call per step sequentially (`22.3s` average latency on `cross_tool_synthesis` questions vs. `11.5s–12.9s` on single-tool categories).

### What We Would Build Next

- **Deeper Primary-Source Domain Retrieval:** SEC EDGAR (`10-K`/`8-K` filings), BIS/Basel Committee PDFs, and FOMC statement indexing via a local vector/BM25 RAG store.
- **Persistent Cross-Run Circuit Breaker & Response Cache:** Persist `CircuitBreaker` state (`state`, `opened_at`, `failure_count`) and short-TTL tool response caches in SQLite (`traces/traces.db`) so repeated CLI runs skip known rate-limited endpoints immediately.
- **Async Parallel Tool Execution (`httpx.AsyncClient`):** Execute independent tool calls concurrently inside a single ReAct step (`asyncio.gather`) to reduce cross-tool synthesis latency.
- **Claim-Level NLI Faithfulness Scoring:** Add an offline/optional Natural Language Inference (NLI) entailment check verifying that every sentence linked to `[n]` is logically entailed by `EvidenceItem[n].snippet`.
