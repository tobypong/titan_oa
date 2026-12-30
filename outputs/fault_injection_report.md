# Fault-Injection & Resilience Evaluation Report

- **Provider / Model:** `gemini/gemini-3-flash-preview`
- **Scenarios Tested:** `5` (all executed against live LLM + live tools)

## Normal vs. Degraded Summary Table

| Scenario | Target | Condition | Normal Facts / Grounded | Degraded Facts / Grounded | Fact Delta | Latency Delta (ms) | Retries | Fallback Chain | CB Final State | Checks |
|---|---|---|---:|---:|---:|---:|---:|---|---|---|
| Scenario A: Transient http_503 x2 on fred (Retry Recovery) | `fred` | `fred: http_503 (count=2)` | 100% / 1.00 | 100% / 1.00 | +0.00 | +13729.4 | 2 | `fred_api` | `CLOSED` | **PASS** |
| Scenario B: Persistent http_503 on arxiv (CircuitBreaker OPEN + OpenAlex Fallback) | `arxiv` | `arxiv: http_503 (persistent, threshold=1)` | 100% / 1.00 | 100% / 1.00 | +0.00 | -316.6 | 2 | `arxiv->openalex` | `OPEN` | **PASS** |
| Scenario C: fred_api fault (Internal fred_api -> fred_csv Fallback) | `fred` | `fred_api: http_503 (persistent)` | 100% / 1.00 | 100% / 1.00 | +0.00 | -4618.5 | 0 | `fred_api -> fred_csv` | `CLOSED` | **PASS** |
| Scenario D: Persistent http_503 on fred (CircuitBreaker OPEN + Fallback) | `fred` | `fred: http_503 (persistent, threshold=1)` | 100% / 1.00 | 67% / 1.00 | -0.33 | +27671.7 | 2 | `fred->wikipedia` | `OPEN` | **PASS** |
| Scenario E: Persistent http_503 on arxiv + openalex (Cascade to Wikipedia Fallback) | `arxiv` | `arxiv + openalex: http_503 (persistent, threshold=1)` | 100% / 1.00 | 100% / 1.00 | +0.00 | +35665.2 | 2 | `arxiv->wikipedia, openalex->wikipedia` | `OPEN` | **PASS** |

## Scenario Details

### Scenario A: Transient http_503 x2 on fred (Retry Recovery)

- **Query:** What is the current US unemployment rate and how has it changed over the past year?
- **Injected Fault:** `fred: http_503 (count=2)`
- **Normal Run (`c57aeaf1b10d`):** status=`completed`, requested=`['fred']`, tools=`['fred']`, evidence=`1`, facts=`100%`, grounded=`1.00`, latency=`13191.3 ms`, cb=`CLOSED`
- **Degraded Run (`9b579de7896e`):** status=`completed`, requested=`['fred']`, tools=`['fred']`, evidence=`1`, facts=`100%`, grounded=`1.00`, latency=`26920.8 ms`, retries=`2`, fallback_used=`False`, fallback_from=`None`, internal_chains=`[['fred_api']]`, cb=`CLOSED`
- **Quality Delta:** fact_coverage=`+0.0000`, grounded_ratio=`+0.0000`, latency=`+13729.4 ms`
- **Verification Checks:**
  - `retries_eq_2`: **PASS**
  - `recovered_without_fallback`: **PASS**
  - `circuit_remains_closed`: **PASS**
  - `zero_fact_loss`: **PASS**
  - `grounded_ok`: **PASS**

### Scenario B: Persistent http_503 on arxiv (CircuitBreaker OPEN + OpenAlex Fallback)

- **Query:** Search arXiv for recent academic research on using machine learning for credit risk assessment.
- **Injected Fault:** `arxiv: http_503 (persistent, threshold=1)`
- **Normal Run (`f9f6992195ce`):** status=`completed`, requested=`['arxiv']`, tools=`['arxiv']`, evidence=`5`, facts=`100%`, grounded=`1.00`, latency=`10354.4 ms`, cb=`CLOSED`
- **Degraded Run (`c59530e03514`):** status=`completed`, requested=`['arxiv']`, tools=`['openalex']`, evidence=`5`, facts=`100%`, grounded=`1.00`, latency=`10037.8 ms`, retries=`2`, fallback_used=`True`, fallback_from=`arxiv`, internal_chains=`[['openalex']]`, cb=`OPEN`
- **Quality Delta:** fact_coverage=`+0.0000`, grounded_ratio=`+0.0000`, latency=`-316.6 ms`
- **Verification Checks:**
  - `retried_before_trip`: **PASS**
  - `circuit_opened`: **PASS**
  - `fallback_used_true`: **PASS**
  - `fallback_from_arxiv`: **PASS**
  - `openalex_evidence_returned`: **PASS**
  - `grounded_ok`: **PASS**

### Scenario C: fred_api fault (Internal fred_api -> fred_csv Fallback)

- **Query:** What is the current US unemployment rate and how has it changed over the past year?
- **Injected Fault:** `fred_api: http_503 (persistent)`
- **Normal Run (`c57aeaf1b10d`):** status=`completed`, requested=`['fred']`, tools=`['fred']`, evidence=`1`, facts=`100%`, grounded=`1.00`, latency=`13191.3 ms`, cb=`CLOSED`
- **Degraded Run (`d727cda32f77`):** status=`completed`, requested=`['fred']`, tools=`['fred']`, evidence=`1`, facts=`100%`, grounded=`1.00`, latency=`8572.8 ms`, retries=`0`, fallback_used=`False`, fallback_from=`None`, internal_chains=`[['fred_api', 'fred_csv']]`, cb=`CLOSED`
- **Quality Delta:** fact_coverage=`+0.0000`, grounded_ratio=`+0.0000`, latency=`-4618.5 ms`
- **Verification Checks:**
  - `internal_fred_api_to_csv_chain`: **PASS**
  - `exact_fred_data_preserved`: **PASS**
  - `zero_fact_loss`: **PASS**
  - `circuit_remains_closed`: **PASS**
  - `grounded_ok`: **PASS**

### Scenario D: Persistent http_503 on fred (CircuitBreaker OPEN + Fallback)

- **Query:** What is the current US unemployment rate and how has it changed over the past year?
- **Injected Fault:** `fred: http_503 (persistent, threshold=1)`
- **Normal Run (`c57aeaf1b10d`):** status=`completed`, requested=`['fred']`, tools=`['fred']`, evidence=`1`, facts=`100%`, grounded=`1.00`, latency=`13191.3 ms`, cb=`CLOSED`
- **Degraded Run (`c6d5d3e9cad4`):** status=`completed`, requested=`['fred']`, tools=`['wikipedia']`, evidence=`2`, facts=`67%`, grounded=`1.00`, latency=`40863.0 ms`, retries=`2`, fallback_used=`True`, fallback_from=`fred`, internal_chains=`[]`, cb=`OPEN`
- **Quality Delta:** fact_coverage=`-0.3333`, grounded_ratio=`+0.0000`, latency=`+27671.7 ms`
- **Verification Checks:**
  - `retried_before_trip`: **PASS**
  - `circuit_opened`: **PASS**
  - `fallback_used_true`: **PASS**
  - `fallback_from_fred`: **PASS**
  - `wikipedia_evidence_returned`: **PASS**
  - `grounded_ok`: **PASS**

### Scenario E: Persistent http_503 on arxiv + openalex (Cascade to Wikipedia Fallback)

- **Query:** Search arXiv for recent academic research on using machine learning for credit risk assessment.
- **Injected Fault:** `arxiv + openalex: http_503 (persistent, threshold=1)`
- **Normal Run (`f9f6992195ce`):** status=`completed`, requested=`['arxiv']`, tools=`['arxiv']`, evidence=`5`, facts=`100%`, grounded=`1.00`, latency=`10354.4 ms`, cb=`CLOSED`
- **Degraded Run (`29df0d5c59bd`):** status=`completed`, requested=`['arxiv', 'openalex']`, tools=`['wikipedia']`, evidence=`3`, facts=`100%`, grounded=`1.00`, latency=`46019.6 ms`, retries=`2`, fallback_used=`True`, fallback_from=`arxiv`, internal_chains=`[]`, cb=`OPEN`
- **Quality Delta:** fact_coverage=`+0.0000`, grounded_ratio=`+0.0000`, latency=`+35665.2 ms`
- **Verification Checks:**
  - `retried_before_trip`: **PASS**
  - `arxiv_circuit_opened`: **PASS**
  - `openalex_circuit_opened`: **PASS**
  - `fallback_used_true`: **PASS**
  - `fallback_from_arxiv`: **PASS**
  - `openalex_attempted_in_cascade`: **PASS**
  - `wikipedia_evidence_returned`: **PASS**
  - `grounded_ok`: **PASS**
