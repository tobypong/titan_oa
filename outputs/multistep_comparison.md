# Single-Pass vs. Multi-Step A/B Comparison

Live comparison on multi-source synthesis questions (**Q4** and **Q6**) using the same LLM provider and live tools.

## Quantitative Metrics Comparison

| Question | Mode | Run ID | Steps | Tool Calls | Tools Used | Evidence | Latency (ms) | Grounded Ratio | Key Facts Covered |
|---|---|---|---:|---:|---|---:|---:|---:|---:|
| Q4 | `single-pass` | `bcb95d4bd163` | 1 | 1 | fred | 1 | 38040.6 | 1.00 | 4/4 (100%) |
| Q4 | `multi-step` | `184f751aef85` | 5 | 4 | fred, wikipedia, openalex | 5 | 22510.6 | 1.00 | 4/4 (100%) |
| Q6 | `single-pass` | `f3cf0416b5ab` | 1 | 1 | openalex | 5 | 37892.7 | 1.00 | 4/4 (100%) |
| Q6 | `multi-step` | `12a6af7703e9` | 4 | 3 | wikipedia, openalex | 4 | 19466.0 | 1.00 | 4/4 (100%) |

## Side-by-Side Full Answers & Qualitative Analysis

### Q4: How did the Federal Reserve's monetary policy response to the 2008 financial crisis differ from its response to COVID-19?

- **Single-Pass (`bcb95d4bd163`):** 1 tool call(s) (fred), 1 evidence items, 38040.6 ms, grounded=1.00, facts=4/4.
- **Multi-Step (`184f751aef85`):** 5 trace steps (4 tool call(s): fred, wikipedia, openalex), 5 evidence items, 22510.6 ms, grounded=1.00, facts=4/4.

#### Single-Pass Full Answer

## Answer
- The Federal Reserve's monetary policy response to the 2008 financial crisis and the COVID-19 pandemic resulted in a significant expansion of its total assets [1]. 
- Between January 2007 and December 2009, the Fed's total assets grew from approximately $874.6 billion to $2.23 trillion [1].
- In response to the COVID-19 pandemic, the Fed's total assets increased from $4.06 trillion in early 2019 to a peak of $8.76 trillion by December 2021 [1].

## Analysis & Caveats
- The provided data tracks the "Total Assets" of the Federal Reserve as a proxy for monetary policy expansion (quantitative easing). 
- The data shows a much larger absolute and relative increase in the balance sheet during the COVID-19 period compared to the 2008 crisis period; however, the provided evidence does not detail the specific policy tools (e.g., interest rate cuts, lending facilities, or specific asset purchase programs) used in either period.
- The analysis is limited to balance sheet size fluctuations and does not account for the velocity of these changes or the specific economic context of each crisis.

## Sources
- [1] Assets: Total Assets: Total Assets (Less Eliminations from Consolidation): Wednesday Level (WALCL) — WALCL, 2026-12-23, https://fred.stlouisfed.org/series/WALCL

#### Multi-Step Full Answer

## Answer
The Federal Reserve’s monetary policy responses to the 2008 financial crisis and the COVID-19 pandemic shared a reliance on unconventional monetary policy (UMP) but differed in scale, speed, and communication strategy.

*   **2008 Financial Crisis:** The Fed initially struggled with traditional instruments, leading officials to improvise by shifting from a focus solely on the size of the balance sheet to manipulating the composition of assets to distribute liquidity [1]. The Fed implemented quantitative easing by purchasing Treasury bonds and other assets [2]. This period marked a transition toward unconventional tools as the federal funds rate was lowered from 5.25% in 2007 to near-zero levels by 2010 [3].
*   **COVID-19 Pandemic:** The response to the pandemic was characterized by a scale of monetary and fiscal intervention unprecedented in modern history [4]. Because high-income countries, including the U.S., entered the pandemic with historically low interest rates, they relied heavily on nonconventional monetary policy tools [4]. The federal funds rate reached a record low of 0.05% in April 2020 [3].
*   **Communication and Strategy:** Research indicates that Fed policy actions and communication were more reactive during the COVID-19 crisis compared to previous crises [5]. During the pandemic, the Fed’s communication strategy showed a distinct focus on financial stability, market volatility, and social welfare, with the discussion of UMP becoming the "new normal" for the Federal Open Market Committee [5].

## Analysis & Caveats
The provided evidence confirms that both crises necessitated a move away from traditional interest-rate targeting toward unconventional balance sheet management. While the evidence highlights that the COVID-19 response was larger in scale and more reactive, it does not provide a direct, side-by-side quantitative comparison of the specific asset-purchase volumes between the two periods. The data from the Federal Reserve (FRED) shows the total asset level grew significantly over the 2007–2021 window, but the specific attribution of these changes to either crisis requires external context beyond the provided snippets.

## Sources
- [1] Crisis and Responses: The Federal Reserve in the Early Stages of the Financial Crisis — 10.1257/jep.23.1.51, 2009-01-01, https://doi.org/10.1257/jep.23.1.51
- [2] 2008 financial crisis — 32005855, 2026-12-29, https://en.wikipedia.org/wiki/2008_financial_crisis
- [3] Federal Funds Effective Rate (FEDFUNDS) — FEDFUNDS, 2026-11-01, https://fred.stlouisfed.org/series/FEDFUNDS
- [4] The Determinants of Fiscal and Monetary Policies During the Covid-19 Crisis — 10.3386/w27461, 2020-07-01, https://doi.org/10.3386/w27461
- [5] Federal Reserve Communication and the COVID‐19 Pandemic — 10.1111/manc.12520, 2025-04-16, https://doi.org/10.1111/manc.12520

#### Qualitative Takeaway
Multi-step orchestration iteratively inspects initial historical context before deciding whether to fetch quantitative FRED time-series (e.g., FEDFUNDS or WALCL) or additional institutional details, whereas single-pass commits to all tool calls upfront in step 0.

### Q6: Explain the relationship between yield curve inversions and recessions. Are there recent academic papers on this topic?

- **Single-Pass (`f3cf0416b5ab`):** 1 tool call(s) (openalex), 5 evidence items, 37892.7 ms, grounded=1.00, facts=4/4.
- **Multi-Step (`12a6af7703e9`):** 4 trace steps (3 tool call(s): wikipedia, openalex), 4 evidence items, 19466.0 ms, grounded=1.00, facts=4/4.

#### Single-Pass Full Answer

## Answer
- The slope of the yield curve is recognized as a useful indicator for forecasting future economic activity [1]. Historically, research has identified the yield curve slope as a component of leading economic indicators used to estimate the probability of a future recession [1].
- While asset prices, including interest rate metrics, have been studied for their predictive power regarding real output growth, their performance as indicators can be unstable over time and across different countries [2].
- The provided evidence does not contain recent academic papers (post-2010) specifically focused on the relationship between yield curve inversions and recessions.

## Analysis & Caveats
- The provided evidence includes foundational research from 1989 and 2003 regarding economic indicators [1, 2] and bond risk premia [3]. However, it does not contain recent literature (e.g., papers published within the last 5–10 years) on the specific topic of yield curve inversions.
- Evidence items [4] and [5] were excluded as they pertain to medical imaging and laser-plasma physics, respectively, and are irrelevant to the query.
- The synthesis relies on the established historical consensus that the yield curve slope is a predictive variable for economic cycles, while noting the caveat that such indicators are not always reliable predictors across all time periods or regions [2].

## Sources
- [1] New Indexes of Coincident and Leading Economic Indicators — 10.1086/654119, 1989-01-01, https://doi.org/10.1086/654119
- [2] Forecasting Output and Inflation: The Role of Asset Prices — 10.1257/jel.41.3.788, 2003-09-01, https://doi.org/10.1257/jel.41.3.788
- [3] Bond Risk Premia — 10.1257/0002828053828581, 2005-02-01, https://doi.org/10.1257/0002828053828581
- [4] Transformers in medical imaging: A survey — 10.1016/j.media.2023.102802, 2023-04-05, https://doi.org/10.1016/j.media.2023.102802
- [5] Ion acceleration by superintense laser-plasma interaction — 10.1103/revmodphys.85.751, 2013-05-10, https://doi.org/10.1103/revmodphys.85.751

#### Multi-Step Full Answer

## Answer
A yield curve inversion occurs when short-term debt instruments (such as 2-year notes or 3-month bills) yield higher returns than long-term bonds (such as 10-year Treasuries) [1]. This is considered an unusual market phenomenon, as longer-term investments typically command higher yields [1].

**Relationship to Recessions**
*   **Leading Indicator:** The inverted yield curve is widely regarded as a reliable leading indicator for economic recessions in the post-WWII era, historically preceding downturns by 7 to 24 months [1].
*   **Economic Mechanism:** Inversions often occur when the Federal Reserve raises the federal funds rate to combat inflation, which pushes up short-term rates [1]. The "expectations theory" suggests that an inversion reflects investor anticipation of future economic weakness; investors may lock in long-term yields in expectation that the Federal Reserve will eventually lower rates to stimulate the economy during a recession [1].
*   **Predictive Reliability:** While historically significant, the indicator's reliability is debated, with some analysts noting it does not always accurately predict recessions [1]. Research suggests that the predictive power of the yield curve can be influenced by the current stance of monetary policy; for instance, an inversion may overstate recession probability if monetary policy is unusually accommodative [2].

**Recent Academic Research**
Academic interest in the yield curve's predictive power remains active:
*   **Global Perspectives:** A 2026 study examined the reliability of the 10-year/3-month spread as a recession forecasting tool across 32 advanced and emerging economies using data through 2025 [3].
*   **Monetary Policy Context:** Research from 2020 highlights the importance of accounting for the "stance of monetary policy" (relative to a neutral federal funds rate) when using the yield curve to forecast recessions [2].
*   **Modeling Improvements:** Earlier foundational work, such as that by Wright (2006), explored how combining the term spread with the level of the federal funds rate and term premium proxies can improve the accuracy of recession-forecasting models [4].

## Analysis & Caveats
The provided evidence includes both general financial definitions and specific academic papers. While the "expectations theory" is a standard economic explanation for yield curve behavior, it is one of several theoretical frameworks. The reliability of the yield curve as a predictor is subject to ongoing academic scrutiny, particularly regarding how different monetary policy environments (e.g., accommodative vs. restrictive) affect the signal. Note that the 2026 paper [3] is a very recent study, and its findings reflect a broad, multi-country analysis rather than a focus solely on the U.S. market.

## Sources
- [1] Inverted yield curve — 4017931, 2026-12-02, https://en.wikipedia.org/wiki/Inverted_yield_curve
- [2] Predicting Recessions Using the Yield Curve: The Role of the Stance of Monetary Policy — W3042370073, 2020-02-01, https://www.bostonfed.org/publications/current-policy-perspectives/2020/predicting-recessions-using-the-yield-curve.aspx
- [3] Investigating Yield Curve Inversions and Recession Forecasting: Evidence from 32 Economies — 10.9734/jemt/2026/v32i51431, 2026-05-20, https://doi.org/10.9734/jemt/2026/v32i51431
- [4] The Yield Curve and Predicting Recessions — 10.17016/feds.2006.07, 2006-03-01, https://doi.org/10.17016/feds.2006.07

#### Qualitative Takeaway
Q6 explicitly spans macroeconomic theory/data (yield curve inversions and recessions) and academic literature (recent arXiv papers). Multi-step refinement inspects retrieved macro context first and then targets complementary arXiv/Wikipedia/FRED evidence, whereas single-pass must anticipate all queries in one planning round.
