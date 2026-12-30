# Single-Pass vs. Multi-Step A/B Comparison

Live comparison on multi-source synthesis questions (**Q4** and **Q6**) using the same LLM provider and live tools.

## Quantitative Metrics Comparison

| Question | Mode | Run ID | Steps | Tool Calls | Tools Used | Evidence | Latency (ms) | Grounded Ratio | Key Facts Covered |
|---|---|---|---:|---:|---|---:|---:|---:|---:|
| Q4 | `single-pass` | `07f34d3a5c74` | 1 | 1 | wikipedia | 2 | 10496.1 | 1.00 | 3/4 (75%) |
| Q4 | `multi-step` | `a719a51d5abd` | 3 | 2 | wikipedia | 5 | 23488.7 | 1.00 | 4/4 (100%) |
| Q6 | `single-pass` | `9c11331ffe07` | 1 | 1 | wikipedia | 3 | 33246.7 | 1.00 | 4/4 (100%) |
| Q6 | `multi-step` | `61cc438fb967` | 4 | 2 | wikipedia | 6 | 26529.5 | 1.00 | 4/4 (100%) |

## Side-by-Side Excerpts & Qualitative Analysis

### Q4: How did the Federal Reserve's monetary policy response to the 2008 financial crisis differ from its response to COVID-19?

- **Single-Pass (`07f34d3a5c74`):** 1 tool call(s) (wikipedia), 2 evidence items, 10496.1 ms, grounded=1.00, facts=3/4.
- **Multi-Step (`a719a51d5abd`):** 3 trace steps (2 tool call(s): wikipedia), 5 evidence items, 23488.7 ms, grounded=1.00, facts=4/4.

#### Single-Pass Answer Excerpt
```markdown
## Answer
In response to the COVID-19 pandemic, the Federal Reserve reduced the federal funds rate target to nearly zero and implemented various liquidity facilities to support financial market functionality and provide economic stimulus [1]. While the Federal Reserve’s remit and duties have expanded over time—partly in response to events like the Great Recession of the 2000s—the provided evidence does not detail the specific monetary policy mechanisms used during the 2008 financial crisis to allow for a direct comparison of the two responses [1, 2].

## Analysis & Caveats
The provided evidence confirms that the Federal Reserve utilized near-zero interest rates and liquidity facilities during the COVID-19 pandemic [1]. However, the evidence is insufficient to perform a comparative analysis of the 2008 financial crisis response. While the sources mention that the 2008 crisis led to an...
```

#### Multi-Step Answer Excerpt
```markdown
## Answer
During both the 2008 financial crisis and the COVID-19 pandemic, the Federal Reserve utilized its monetary policy tools to stabilize the economy. In response to the COVID-19 pandemic, the Federal Reserve reduced the federal funds rate target to nearly zero and implemented various liquidity facilities to maintain financial market functionality and provide economic stimulus [1, 4]. While the provided evidence confirms that the Federal Reserve lowered interest rates during the period leading up to the 2008 financial crisis (2000–2003) [5], the specific comparative mechanics of the Fed's active intervention during the 2008 crisis versus the 2020 pandemic are not detailed in the provided source material.

## Analysis & Caveats
The provided sources confirm that the Federal Reserve employed interest rate cuts and liquidity facilities during the COVID-19 pandemic [1, 4]. However, th...
```

#### Qualitative Takeaway
Multi-step orchestration iteratively inspects initial historical context before deciding whether to fetch quantitative FRED time-series (e.g., FEDFUNDS or WALCL) or additional institutional details, whereas single-pass commits to all tool calls upfront in step 0.

### Q6: Explain the relationship between yield curve inversions and recessions. Are there recent academic papers on this topic?

- **Single-Pass (`9c11331ffe07`):** 1 tool call(s) (wikipedia), 3 evidence items, 33246.7 ms, grounded=1.00, facts=4/4.
- **Multi-Step (`61cc438fb967`):** 4 trace steps (2 tool call(s): wikipedia), 6 evidence items, 26529.5 ms, grounded=1.00, facts=4/4.

#### Single-Pass Answer Excerpt
```markdown
## Answer
A yield curve inversion occurs when short-term debt instruments yield higher returns than longer-term bonds, a reversal of the typical market expectation where longer maturities provide higher yields [2]. Analysts frequently measure this by comparing the 10-year U.S. Treasury yield against the 2-year Treasury note or the 3-month Treasury bill [1, 2]. 

Historically, a sustained inversion of the yield curve has preceded U.S. recessions [1]. Consequently, central banks and economists utilize the term spread—the difference between long-term and short-term yields—as a key input in models designed to estimate the probability of a future recession [1]. A recession is defined as a significant, widespread decline in economic activity, typically characterized by drops in GDP, income, employment, and industrial production [3].

## Analysis & Caveats
- **Synthesis:** The provided evide...
```

#### Multi-Step Answer Excerpt
```markdown
## Answer
- A yield curve inversion occurs when short-term debt instruments yield higher returns than longer-term bonds [2, 5]. This is considered an unusual market phenomenon, as investors typically expect higher yields for longer maturities [2, 5].
- Analysts commonly measure this inversion by comparing the 10-year U.S. Treasury yield against the 2-year Treasury note or the 3-month Treasury bill [1, 2, 5].
- Historically, a sustained inversion of the yield curve has preceded U.S. recessions [1, 4]. Consequently, central banks and economists utilize these "term spreads" in models to estimate the probability of a future recession [1, 4].
- A recession is defined as a broad decline in economic activity, often characterized by drops in GDP, income, employment, and production [3, 6].

## Analysis & Caveats
- The provided evidence confirms the historical correlation between yield curve in...
```

#### Qualitative Takeaway
Q6 explicitly spans macroeconomic theory/data (yield curve inversions and recessions) and academic literature (recent arXiv papers). Multi-step refinement inspects retrieved macro context first and then targets complementary arXiv/Wikipedia/FRED evidence, whereas single-pass must anticipate all queries in one planning round.
