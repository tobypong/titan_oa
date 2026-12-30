# Claim-Level Grounding Audit Report

- **Generated At:** `2026-12-30T08:40:22Z`
- **Input Snapshot:** `outputs\reference_answers.json`
- **Audited Generator:** `gemini/gemini-3-flash-preview`
- **Verifier (Auditor):** `gemini/gemini-3-flash-preview`
- **Cross-Family Fallback Used:** `True` (groq (http_4xx): groq HTTP 404: {"error":{"message":"The model `llama-3.3-70b-versatile` does not exist or you do not have access to it.","type":"invalid_request_error","code":"model_not_found"}}
)

## Summary Metrics

- **Questions Audited:** 8 (Passed: 8, Pass Rate: 100.0%)
- **Total Claims Extracted:** 48
- **Supported Claims:** 48
- **Partially Supported Claims:** 0
- **Unsupported Claims:** 0
- **Aggregate Support Ratio:** 1.0000

## Per-Question Audit Table

| ID | Category | Run ID | Out of Scope | Claims | Supported | Partial | Unsupported | Support Ratio | Passed | Verifier | Latency (ms) |
|---|---|---|---|---:|---:|---:|---:|---:|:---:|---|---:|
| Q1 | single_source_factual | `550ccf114b66` | False | 6 | 6 | 0 | 0 | 1.0000 | PASS | `gemini/gemini-3.1-flash-lite` | 1606.2 |
| Q2 | single_source_factual | `dc848bf1d708` | False | 7 | 7 | 0 | 0 | 1.0000 | PASS | `gemini/gemini-3.1-flash-lite` | 1687.5 |
| Q3 | academic_arxiv | `55b09716a21a` | False | 8 | 8 | 0 | 0 | 1.0000 | PASS | `gemini/gemini-3.1-flash-lite` | 2179.6 |
| Q4 | cross_tool_synthesis | `184f751aef85` | False | 9 | 9 | 0 | 0 | 1.0000 | PASS | `gemini/gemini-3.1-flash-lite` | 2103.4 |
| Q5 | fred_macro_data | `d4d1869bdd4e` | False | 2 | 2 | 0 | 0 | 1.0000 | PASS | `gemini/gemini-3.1-flash-lite` | 897.0 |
| Q6 | cross_tool_synthesis | `12a6af7703e9` | False | 10 | 10 | 0 | 0 | 1.0000 | PASS | `gemini/gemini-3.1-flash-lite` | 2571.8 |
| Q7 | out_of_scope_refusal | `0000789df19c` | True | 0 | 0 | 0 | 0 | 1.0000 | PASS | `gemini/gemini-3-flash-preview` | 0.0 |
| Q8 | cross_tool_synthesis | `7112c4785ec2` | False | 6 | 6 | 0 | 0 | 1.0000 | PASS | `gemini/gemini-3.1-flash-lite` | 2071.1 |

## Flagged Claims

No unsupported or partially supported claims flagged across audited questions.
