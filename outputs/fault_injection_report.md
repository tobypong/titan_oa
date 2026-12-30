# Fault-Injection & Resilience Evaluation Report

- **Provider / Model:** `gemini/gemini-3-flash-preview`
- **Scenarios Tested:** `4` (all executed against live LLM + live tools)

## Normal vs. Degraded Summary Table

| Scenario | Target | Condition | Normal Facts / Grounded | Degraded Facts / Grounded | Fact Delta | Latency Delta (ms) | Retries | Fallback Chain | CB Final State | Checks |
|---|---|---|---:|---:|---:|---:|---:|---|---|---|
| Scenario A: Transient http_503 x2 on fred (Retry Recovery) | `fred` | `fred: http_503 (count=2)` | 100% / 1.00 | 100% / 1.00 | +0.00 | -1015.5 | 2 | `fred_api` | `CLOSED` | **PASS** |
| Scenario B: Persistent http_503 on arxiv (CircuitBreaker OPEN + Fallback) | `arxiv` | `arxiv: http_503 (persistent, threshold=1)` | 100% / 1.00 | 100% / 1.00 | +0.00 | -30382.8 | 2 | `arxiv->wikipedia, arxiv->wikipedia` | `OPEN` | **PASS** |
| Scenario C: fred_api fault (Internal fred_api -> fred_csv Fallback) | `fred` | `fred_api: http_503 (persistent)` | 100% / 1.00 | 100% / 1.00 | +0.00 | -1098.0 | 0 | `fred_api -> fred_csv` | `CLOSED` | **PASS** |
| Scenario D: Persistent http_503 on fred (CircuitBreaker OPEN + Fallback) | `fred` | `fred: http_503 (persistent, threshold=1)` | 100% / 1.00 | 100% / 1.00 | +0.00 | +37570.1 | 2 | `fred->wikipedia` | `OPEN` | **PASS** |

## Scenario Details

### Scenario A: Transient http_503 x2 on fred (Retry Recovery)

- **Query:** What is the current US unemployment rate and how has it changed over the past year?
- **Injected Fault:** `fred: http_503 (count=2)`
- **Normal Run (`1adc35e7561c`):** status=`completed`, requested=`['fred']`, tools=`['fred']`, evidence=`1`, facts=`100%`, grounded=`1.00`, latency=`9972.8 ms`, cb=`CLOSED`
- **Degraded Run (`cf371f24cdb6`):** status=`completed`, requested=`['fred']`, tools=`['fred']`, evidence=`1`, facts=`100%`, grounded=`1.00`, latency=`8957.3 ms`, retries=`2`, fallback_used=`False`, fallback_from=`None`, internal_chains=`[['fred_api']]`, cb=`CLOSED`
- **Quality Delta:** fact_coverage=`+0.0000`, grounded_ratio=`+0.0000`, latency=`-1015.5 ms`
- **Verification Checks:**
  - `retries_eq_2`: **PASS**
  - `recovered_without_fallback`: **PASS**
  - `circuit_remains_closed`: **PASS**
  - `zero_fact_loss`: **PASS**
  - `grounded_ok`: **PASS**

### Scenario B: Persistent http_503 on arxiv (CircuitBreaker OPEN + Fallback)

- **Query:** What recent academic research exists on using machine learning for credit risk assessment?
- **Injected Fault:** `arxiv: http_503 (persistent, threshold=1)`
- **Normal Run (`6bf2e4da7ed8`):** status=`max_steps_reached`, requested=`['arxiv']`, tools=`['wikipedia']`, evidence=`6`, facts=`100%`, grounded=`1.00`, latency=`47157.2 ms`, cb=`CLOSED`
- **Degraded Run (`f79744ad8e30`):** status=`max_steps_reached`, requested=`['arxiv']`, tools=`['wikipedia']`, evidence=`6`, facts=`100%`, grounded=`1.00`, latency=`16774.3 ms`, retries=`2`, fallback_used=`True`, fallback_from=`arxiv`, internal_chains=`[]`, cb=`OPEN`
- **Quality Delta:** fact_coverage=`+0.0000`, grounded_ratio=`+0.0000`, latency=`-30382.8 ms`
- **Verification Checks:**
  - `retried_before_trip`: **PASS**
  - `circuit_opened`: **PASS**
  - `fallback_used_true`: **PASS**
  - `fallback_from_arxiv`: **PASS**
  - `wikipedia_evidence_returned`: **PASS**
  - `grounded_ok`: **PASS**

### Scenario C: fred_api fault (Internal fred_api -> fred_csv Fallback)

- **Query:** What is the current US unemployment rate and how has it changed over the past year?
- **Injected Fault:** `fred_api: http_503 (persistent)`
- **Normal Run (`1adc35e7561c`):** status=`completed`, requested=`['fred']`, tools=`['fred']`, evidence=`1`, facts=`100%`, grounded=`1.00`, latency=`9972.8 ms`, cb=`CLOSED`
- **Degraded Run (`161d3daae56f`):** status=`completed`, requested=`['fred']`, tools=`['fred']`, evidence=`1`, facts=`100%`, grounded=`1.00`, latency=`8874.8 ms`, retries=`0`, fallback_used=`False`, fallback_from=`None`, internal_chains=`[['fred_api', 'fred_csv']]`, cb=`CLOSED`
- **Quality Delta:** fact_coverage=`+0.0000`, grounded_ratio=`+0.0000`, latency=`-1098.0 ms`
- **Verification Checks:**
  - `internal_fred_api_to_csv_chain`: **PASS**
  - `exact_fred_data_preserved`: **PASS**
  - `zero_fact_loss`: **PASS**
  - `circuit_remains_closed`: **PASS**
  - `grounded_ok`: **PASS**

### Scenario D: Persistent http_503 on fred (CircuitBreaker OPEN + Fallback)

- **Query:** What is the current US unemployment rate and how has it changed over the past year?
- **Injected Fault:** `fred: http_503 (persistent, threshold=1)`
- **Normal Run (`1adc35e7561c`):** status=`completed`, requested=`['fred']`, tools=`['fred']`, evidence=`1`, facts=`100%`, grounded=`1.00`, latency=`9972.8 ms`, cb=`CLOSED`
- **Degraded Run (`4832d63565c2`):** status=`max_steps_reached`, requested=`['fred']`, tools=`['wikipedia']`, evidence=`2`, facts=`100%`, grounded=`1.00`, latency=`47542.9 ms`, retries=`2`, fallback_used=`True`, fallback_from=`fred`, internal_chains=`[]`, cb=`OPEN`
- **Quality Delta:** fact_coverage=`+0.0000`, grounded_ratio=`+0.0000`, latency=`+37570.1 ms`
- **Verification Checks:**
  - `retried_before_trip`: **PASS**
  - `circuit_opened`: **PASS**
  - `fallback_used_true`: **PASS**
  - `fallback_from_fred`: **PASS**
  - `wikipedia_evidence_returned`: **PASS**
  - `grounded_ok`: **PASS**
