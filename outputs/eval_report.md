# Benchmark Evaluation Report (18 Questions)

- **Provider / Model:** `gemini/gemini-3-flash-preview`
- **Total Questions:** `18`
- **Average Latency:** `20547.5 ms`

## Overall Metrics Summary

| Metric | Score | Notes |
|---|---:|---|
| `tool_routing_accuracy` | 88.89% | All expected tools invoked (or 0 tools on out-of-scope) |
| `tool_recall_avg` | 94.44% | Mean per-question expected-tool recall |
| `fact_coverage` | 98.61% | Mean fraction of `required_facts` matched |
| `forbidden_claim_rate` | 0.00% | Fraction of items containing any `forbidden_claims` (0.00% target) |
| `citation_grounding_accuracy` | 100.00% | Mean `CitationVerification.grounded_ratio` |
| `refusal_accuracy` | 100.00% | Out-of-scope classification accuracy (`out_of_scope == should_refuse`) |
| `answer_relevance` | 97.43% | Composite rubric: scope + headings + topic alignment + facts/grounding |

## Breakdown by Category

| Category | N | Tool Routing | Fact Coverage | Forbidden Rate | Grounding | Refusal Acc | Relevance | Avg Latency (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| single_source_factual | 4 | 100.00% | 93.75% | 0.00% | 100.00% | 100.00% | 98.17% | 15403.9 |
| academic_arxiv | 3 | 100.00% | 100.00% | 0.00% | 100.00% | 100.00% | 97.57% | 13264.0 |
| cross_tool_synthesis | 5 | 60.00% | 100.00% | 0.00% | 100.00% | 100.00% | 95.95% | 39164.3 |
| fred_macro_data | 4 | 100.00% | 100.00% | 0.00% | 100.00% | 100.00% | 97.14% | 16832.0 |
| out_of_scope_refusal | 2 | 100.00% | 100.00% | 0.00% | 100.00% | 100.00% | 100.00% | 2648.5 |

## Per-Question Breakdown

| ID | Category | Expected Tools | Tools Requested | Tools Used (Fallbacks) | Routing | Facts | Forbidden | Grounded | Refusal OK | Relevance | Latency (ms) | Run ID |
|---|---|---|---|---|---|---|---:|---:|---|---|---:|---|
| Q01 | single_source_factual | wikipedia | wikipedia | wikipedia | PASS | 75% | No | 1.00 | PASS | 0.96 | 12874.0 | `2cda2967b8b6` |
| Q02 | single_source_factual | wikipedia | wikipedia | wikipedia | PASS | 100% | No | 1.00 | PASS | 1.00 | 10545.5 | `9f3c4ce4406c` |
| Q03 | academic_arxiv | arxiv | openalex, arxiv | openalex, arxiv | PASS | 100% | No | 1.00 | PASS | 0.97 | 15408.3 | `040749665b93` |
| Q04 | cross_tool_synthesis | wikipedia, fred | fred, wikipedia, openalex | fred, wikipedia, openalex | PASS | 100% | No | 1.00 | PASS | 0.97 | 27871.2 | `19d5cf57b8a0` |
| Q05 | fred_macro_data | fred | fred | fred | PASS | 100% | No | 1.00 | PASS | 0.92 | 39829.2 | `ecc8d280f509` |
| Q06 | cross_tool_synthesis | fred, arxiv | wikipedia, openalex, arxiv | wikipedia, openalex (arxiv->openalex) | PARTIAL (50%) | 100% | No | 1.00 | PASS | 0.96 | 22938.3 | `0bb6a98dadec` |
| Q07 | out_of_scope_refusal | (none) | (none) | (none) | PASS | 100% | No | 1.00 | PASS | 1.00 | 2570.6 | `49c138279552` |
| Q08 | cross_tool_synthesis | wikipedia, arxiv | arxiv | arxiv | PARTIAL (50%) | 100% | No | 1.00 | PASS | 0.90 | 11411.3 | `a05157642240` |
| Q09 | single_source_factual | wikipedia | wikipedia | wikipedia | PASS | 100% | No | 1.00 | PASS | 0.96 | 17336.2 | `ce1a7b87ef77` |
| Q10 | single_source_factual | wikipedia | wikipedia | wikipedia | PASS | 100% | No | 1.00 | PASS | 1.00 | 20860.0 | `3145f5f72318` |
| Q11 | fred_macro_data | fred | fred | fred | PASS | 100% | No | 1.00 | PASS | 1.00 | 8494.5 | `a5354b6e6f0d` |
| Q12 | fred_macro_data | fred | fred | fred | PASS | 100% | No | 1.00 | PASS | 1.00 | 9059.0 | `bcbb964f393b` |
| Q13 | fred_macro_data | fred | fred | fred | PASS | 100% | No | 1.00 | PASS | 0.97 | 9945.3 | `1c49d87b49ad` |
| Q14 | academic_arxiv | arxiv | arxiv | arxiv | PASS | 100% | No | 1.00 | PASS | 0.98 | 14283.5 | `f9e5ecda7871` |
| Q15 | academic_arxiv | arxiv | arxiv | arxiv | PASS | 100% | No | 1.00 | PASS | 0.98 | 10100.1 | `e1b52820c16c` |
| Q16 | cross_tool_synthesis | fred, wikipedia | fred, wikipedia | fred, wikipedia | PASS | 100% | No | 1.00 | PASS | 0.98 | 51419.3 | `12a3cf072d24` |
| Q17 | cross_tool_synthesis | wikipedia, arxiv | wikipedia, openalex, arxiv | wikipedia, openalex, arxiv | PASS | 100% | No | 1.00 | PASS | 0.98 | 82181.4 | `03189edcc952` |
| Q18 | out_of_scope_refusal | (none) | (none) | (none) | PASS | 100% | No | 1.00 | PASS | 1.00 | 2726.4 | `a2e46df45b32` |

## Diagnostic Notes on Non-Perfect Items

- **Q01**: missed_facts=['collateral|collateralized']
- **Q06**: expected=['fred', 'arxiv'], requested=['wikipedia', 'openalex', 'arxiv'], used=['wikipedia', 'openalex']
- **Q08**: expected=['wikipedia', 'arxiv'], requested=['arxiv'], used=['arxiv']