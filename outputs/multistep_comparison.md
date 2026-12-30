# Single-Pass vs. Multi-Step A/B Comparison

Live comparison on multi-source synthesis questions (**Q4** and **Q6**) using the same LLM provider and live tools.

## Quantitative Metrics Comparison

| Question | Mode | Run ID | Steps | Tool Calls | Tools Used | Evidence | Latency (ms) | Grounded Ratio | Key Facts Covered |
|---|---|---|---:|---:|---|---:|---:|---:|---:|
| Q4 | `single-pass` | `af1e891b7c07` | 1 | 1 | wikipedia | 3 | 20789.5 | 1.00 | 4/4 (100%) |
| Q4 | `multi-step` | `0af623b2cce6` | 4 | 4 | wikipedia, fred, openalex | 10 | 39800.0 | 1.00 | 4/4 (100%) |
| Q6 | `single-pass` | `eda2627d985e` | 1 | 1 | wikipedia | 3 | 15302.9 | 1.00 | 4/4 (100%) |
| Q6 | `multi-step` | `18434e37e517` | 4 | 4 | wikipedia, fred, openalex, arxiv | 10 | 51108.3 | 1.00 | 4/4 (100%) |

## Side-by-Side Full Answers & Qualitative Analysis

### Q4: How did the Federal Reserve's monetary policy response to the 2008 financial crisis differ from its response to COVID-19?

- **Single-Pass (`af1e891b7c07`):** 1 tool call(s) (wikipedia), 3 evidence items, 20789.5 ms, grounded=1.00, facts=4/4.
- **Multi-Step (`0af623b2cce6`):** 4 trace steps (4 tool call(s): wikipedia, fred, openalex), 10 evidence items, 39800.0 ms, grounded=1.00, facts=4/4.

#### Single-Pass Full Answer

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

#### Multi-Step Full Answer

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

#### Qualitative Takeaway
Multi-step orchestration iteratively inspects initial historical context before deciding whether to fetch quantitative FRED time-series (e.g., FEDFUNDS or WALCL) or additional institutional details, whereas single-pass commits to all tool calls upfront in step 0.

### Q6: Explain the relationship between yield curve inversions and recessions. Are there recent academic papers on this topic?

- **Single-Pass (`eda2627d985e`):** 1 tool call(s) (wikipedia), 3 evidence items, 15302.9 ms, grounded=1.00, facts=4/4.
- **Multi-Step (`18434e37e517`):** 4 trace steps (4 tool call(s): wikipedia, fred, openalex, arxiv), 10 evidence items, 51108.3 ms, grounded=1.00, facts=4/4.

#### Single-Pass Full Answer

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

#### Multi-Step Full Answer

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

#### Qualitative Takeaway
Q6 explicitly spans macroeconomic theory/data (yield curve inversions and recessions) and academic literature (recent arXiv papers). Multi-step refinement inspects retrieved macro context first and then targets complementary arXiv/Wikipedia/FRED evidence, whereas single-pass must anticipate all queries in one planning round.
