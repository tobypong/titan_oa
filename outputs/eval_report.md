# Benchmark Evaluation Report (18 Questions)

- **Provider / Model:** `gemini/gemini-3-flash-preview`
- **Total Questions:** `18`
- **Average Latency:** `23420.1 ms`

## Overall Metrics Summary

| Metric | Score | Notes |
|---|---:|---|
| `tool_routing_accuracy` | 83.33% | All expected tools invoked (or 0 tools on out-of-scope) |
| `tool_recall_avg` | 91.67% | Mean per-question expected-tool recall |
| `fact_coverage` | 98.61% | Mean fraction of `required_facts` matched |
| `forbidden_claim_rate` | 0.00% | Fraction of items containing any `forbidden_claims` (0.00% target) |
| `citation_grounding_accuracy` | 99.54% | Mean `CitationVerification.grounded_ratio` |
| `refusal_accuracy` | 100.00% | Out-of-scope classification accuracy (`out_of_scope == should_refuse`) |
| `answer_relevance` | 97.95% | Composite rubric: scope + headings + topic alignment + facts/grounding |

## Breakdown by Category

| Category | N | Tool Routing | Fact Coverage | Forbidden Rate | Grounding | Refusal Acc | Relevance | Avg Latency (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| single_source_factual | 4 | 100.00% | 100.00% | 0.00% | 97.92% | 100.00% | 96.71% | 12267.8 |
| academic_arxiv | 3 | 100.00% | 100.00% | 0.00% | 100.00% | 100.00% | 97.57% | 30157.0 |
| cross_tool_synthesis | 5 | 40.00% | 95.00% | 0.00% | 100.00% | 100.00% | 98.37% | 40276.1 |
| fred_macro_data | 4 | 100.00% | 100.00% | 0.00% | 100.00% | 100.00% | 97.92% | 18684.2 |
| out_of_scope_refusal | 2 | 100.00% | 100.00% | 0.00% | 100.00% | 100.00% | 100.00% | 2951.4 |

## Per-Question Breakdown

| ID | Category | Expected Tools | Tools Requested | Tools Used (Fallbacks) | Routing | Facts | Forbidden | Grounded | Refusal OK | Relevance | Latency (ms) | Run ID |
|---|---|---|---|---|---|---|---:|---:|---|---|---:|---|
| Q01 | single_source_factual | wikipedia | wikipedia | wikipedia | PASS | 100% | No | 1.00 | PASS | 1.00 | 9612.6 | `a0aadad504ad` |
| Q02 | single_source_factual | wikipedia | wikipedia | wikipedia | PASS | 100% | No | 1.00 | PASS | 1.00 | 9104.2 | `ed4c39026f1c` |
| Q03 | academic_arxiv | arxiv | arxiv | wikipedia (arxiv->wikipedia) | PASS | 100% | No | 1.00 | PASS | 0.97 | 34406.7 | `86767057eb72` |
| Q04 | cross_tool_synthesis | wikipedia, fred | wikipedia, arxiv | wikipedia (arxiv->wikipedia) | PARTIAL (50%) | 75% | No | 1.00 | PASS | 0.94 | 22908.2 | `30e573809bcd` |
| Q05 | fred_macro_data | fred | fred | fred | PASS | 100% | No | 1.00 | PASS | 0.92 | 45367.7 | `7d66c077246f` |
| Q06 | cross_tool_synthesis | fred, arxiv | arxiv | wikipedia (arxiv->wikipedia) | PARTIAL (50%) | 100% | No | 1.00 | PASS | 1.00 | 56085.7 | `ca8046f55cd8` |
| Q07 | out_of_scope_refusal | (none) | (none) | (none) | PASS | 100% | No | 1.00 | PASS | 1.00 | 2931.4 | `a704f3e6b411` |
| Q08 | cross_tool_synthesis | wikipedia, arxiv | arxiv | wikipedia (arxiv->wikipedia) | PARTIAL (50%) | 100% | No | 1.00 | PASS | 1.00 | 17531.5 | `d5ee017a0ec7` |
| Q09 | single_source_factual | wikipedia | wikipedia | wikipedia | PASS | 100% | No | 0.92 | PASS | 0.95 | 19639.4 | `f5404b9295dd` |
| Q10 | single_source_factual | wikipedia | wikipedia | wikipedia | PASS | 100% | No | 1.00 | PASS | 0.92 | 10714.9 | `824610412acf` |
| Q11 | fred_macro_data | fred | fred | fred | PASS | 100% | No | 1.00 | PASS | 1.00 | 10569.5 | `97af61784f85` |
| Q12 | fred_macro_data | fred | fred | fred | PASS | 100% | No | 1.00 | PASS | 1.00 | 9872.3 | `b966022db0c7` |
| Q13 | fred_macro_data | fred | fred | fred | PASS | 100% | No | 1.00 | PASS | 1.00 | 8927.1 | `cc388827aa75` |
| Q14 | academic_arxiv | arxiv | arxiv | wikipedia (arxiv->wikipedia) | PASS | 100% | No | 1.00 | PASS | 0.98 | 39147.2 | `8afec42db9f6` |
| Q15 | academic_arxiv | arxiv | arxiv | wikipedia (arxiv->wikipedia) | PASS | 100% | No | 1.00 | PASS | 0.98 | 16917.1 | `156a47a93e80` |
| Q16 | cross_tool_synthesis | fred, wikipedia | fred, wikipedia | fred, wikipedia | PASS | 100% | No | 1.00 | PASS | 0.98 | 17414.8 | `98d3d78a86d3` |
| Q17 | cross_tool_synthesis | wikipedia, arxiv | wikipedia, arxiv | wikipedia (arxiv->wikipedia) | PASS | 100% | No | 1.00 | PASS | 1.00 | 87440.3 | `d304ec130fed` |
| Q18 | out_of_scope_refusal | (none) | (none) | (none) | PASS | 100% | No | 1.00 | PASS | 1.00 | 2971.5 | `242ec6966488` |

## Diagnostic Notes on Non-Perfect Items

- **Q04**: expected=['wikipedia', 'fred'], requested=['wikipedia', 'arxiv'], used=['wikipedia']; missed_facts=['quantitative easing|qe|asset purchase|balance sheet']
- **Q06**: expected=['fred', 'arxiv'], requested=['arxiv'], used=['wikipedia']
- **Q08**: expected=['wikipedia', 'arxiv'], requested=['arxiv'], used=['wikipedia']