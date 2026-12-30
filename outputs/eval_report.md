# Benchmark Evaluation Report (18 Questions)

- **Provider / Model:** `gemini/gemini-3-flash-preview`
- **Total Questions:** `18`
- **Average Latency:** `15637.7 ms`

## Overall Metrics Summary

| Metric | Score | Notes |
|---|---:|---|
| `tool_routing_accuracy` | 94.44% | All expected tools invoked (or 0 tools on out-of-scope) |
| `tool_recall_avg` | 97.22% | Mean per-question expected-tool recall |
| `fact_coverage` | 100.00% | Mean fraction of `required_facts` matched |
| `forbidden_claim_rate` | 0.00% | Fraction of items containing any `forbidden_claims` (0.00% target) |
| `citation_grounding_accuracy` | 99.54% | Mean `CitationVerification.grounded_ratio` |
| `refusal_accuracy` | 100.00% | Out-of-scope classification accuracy (`out_of_scope == should_refuse`) |
| `answer_relevance` | 98.07% | Composite rubric: scope + headings + topic alignment + facts/grounding |

## Breakdown by Category

| Category | N | Tool Routing | Fact Coverage | Forbidden Rate | Grounding | Refusal Acc | Relevance | Avg Latency (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| single_source_factual | 4 | 100.00% | 100.00% | 0.00% | 97.92% | 100.00% | 98.65% | 12151.7 |
| academic_arxiv | 3 | 100.00% | 100.00% | 0.00% | 100.00% | 100.00% | 96.88% | 12931.6 |
| cross_tool_synthesis | 5 | 80.00% | 100.00% | 0.00% | 100.00% | 100.00% | 97.66% | 22261.7 |
| fred_macro_data | 4 | 100.00% | 100.00% | 0.00% | 100.00% | 100.00% | 97.92% | 11499.0 |
| out_of_scope_refusal | 2 | 100.00% | 100.00% | 0.00% | 100.00% | 100.00% | 100.00% | 18386.2 |

## Per-Question Breakdown

| ID | Category | Expected Tools | Tools Requested | Tools Used (Fallbacks) | Routing | Facts | Forbidden | Grounded | Refusal OK | Relevance | Latency (ms) | Run ID |
|---|---|---|---|---|---|---|---:|---:|---|---|---:|---|
| Q01 | single_source_factual | wikipedia | wikipedia | wikipedia | PASS | 100% | No | 1.00 | PASS | 1.00 | 10536.5 | `887fed09d4e0` |
| Q02 | single_source_factual | wikipedia | wikipedia | wikipedia | PASS | 100% | No | 1.00 | PASS | 1.00 | 9737.0 | `c6b434043545` |
| Q03 | academic_arxiv | arxiv | openalex, arxiv | openalex, arxiv | PASS | 100% | No | 1.00 | PASS | 0.97 | 17850.8 | `41475d1efe3b` |
| Q04 | cross_tool_synthesis | wikipedia, fred | fred, wikipedia | fred, wikipedia | PASS | 100% | No | 1.00 | PASS | 0.97 | 17990.0 | `24921ae083e4` |
| Q05 | fred_macro_data | fred | fred | fred | PASS | 100% | No | 1.00 | PASS | 0.92 | 18121.9 | `abdaa2073f57` |
| Q06 | cross_tool_synthesis | fred, arxiv | wikipedia, openalex, fred | wikipedia, openalex, fred | PASS | 100% | No | 1.00 | PASS | 1.00 | 49390.3 | `0a327df9c776` |
| Q07 | out_of_scope_refusal | (none) | (none) | (none) | PASS | 100% | No | 1.00 | PASS | 1.00 | 33726.8 | `732b8d8287d9` |
| Q08 | cross_tool_synthesis | wikipedia, arxiv | arxiv | arxiv | PARTIAL (50%) | 100% | No | 1.00 | PASS | 0.95 | 10938.1 | `ceb631294ac1` |
| Q09 | single_source_factual | wikipedia | wikipedia | wikipedia | PASS | 100% | No | 0.92 | PASS | 0.99 | 18730.7 | `db1a5f50ad05` |
| Q10 | single_source_factual | wikipedia | wikipedia | wikipedia | PASS | 100% | No | 1.00 | PASS | 0.96 | 9602.6 | `7c3c6e149d4c` |
| Q11 | fred_macro_data | fred | fred | fred | PASS | 100% | No | 1.00 | PASS | 1.00 | 9410.9 | `973cd80dda4c` |
| Q12 | fred_macro_data | fred | fred | fred | PASS | 100% | No | 1.00 | PASS | 1.00 | 9385.6 | `52a2a66689c8` |
| Q13 | fred_macro_data | fred | fred | fred | PASS | 100% | No | 1.00 | PASS | 1.00 | 9077.6 | `682b68a0c939` |
| Q14 | academic_arxiv | arxiv | arxiv | arxiv | PASS | 100% | No | 1.00 | PASS | 0.98 | 10970.1 | `433a91591a27` |
| Q15 | academic_arxiv | arxiv | arxiv | arxiv | PASS | 100% | No | 1.00 | PASS | 0.96 | 9973.8 | `f6b9cb599c00` |
| Q16 | cross_tool_synthesis | fred, wikipedia | fred, wikipedia | fred, wikipedia | PASS | 100% | No | 1.00 | PASS | 0.98 | 17994.8 | `226438857357` |
| Q17 | cross_tool_synthesis | wikipedia, arxiv | wikipedia, openalex | wikipedia, openalex | PASS | 100% | No | 1.00 | PASS | 0.98 | 14995.3 | `43f8337ed8eb` |
| Q18 | out_of_scope_refusal | (none) | (none) | (none) | PASS | 100% | No | 1.00 | PASS | 1.00 | 3045.5 | `cc5a84f33230` |

## Diagnostic Notes on Non-Perfect Items

- **Q08**: expected=['wikipedia', 'arxiv'], requested=['arxiv'], used=['arxiv']