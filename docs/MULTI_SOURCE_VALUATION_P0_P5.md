# Multi-source investment valuation: P0–P5

Agreed scope: 2026-12-14 KST. The product infers investment judgments from
available financial evidence. Official filing verification remains a distinct
source capability, not a prerequisite for every provider-based valuation.

## P0: explicit source and use policy

- Preserve official EPS/BPS results and their validators. A provider value is
  never relabelled as an officially verified value.
- Reuse already admitted Finnhub and Kiwoom responses and exact security binding.
  Existing native PER/PBR/forwardPE judgments and KIS FY1 estimates remain usable.
- Direct positive Finnhub TTM EPS and quarterly BPS can support conditional
  investment scenarios. An unreported fiscal end remains explicitly unknown;
  retrieval time is not a publication date. Direct positive Kiwoom EPS/BPS with
  unspecified periods can support labelled sensitivity, not invented TTM/FY1.
- A ratio alone supplies no EPS/BPS. Do not invert PER, PBR or forwardPE. Do not
  annualize a quarter or infer a period from a matching historical number.
- Keep native provider multiples, calculations using a chosen direct denominator,
  and model-assumed valuation multiples visibly distinct. Preserve source/value
  disagreements; do not silently average or prefer a value because it looks cheap.
- Availability permits a review, not an automatic preferred price or BUY.
  Current-price comparability and business suitability remain separate questions.

## P1: extend the existing method owner

Use an explicit fresh-input policy marker. Unmarked saved inputs retain their
original denominator serialization, registry, schemas, deterministic replay and
selection. Add reported EPS alongside FY1 EPS and BPS, and attach minimal source
context to new denominators. Reuse existing context binding, alias ownership,
catalog calculation and selection; do not add a parallel valuation engine.

## P2: economically explained scenarios and truthful presentation

Add BUSINESS_JUDGMENT low/base/high multiples with supporting business evidence,
material opposing evidence, boundary explanations and invalidation conditions.
These multiples are model assumptions, not market statistics or observed peers.
Unexplained multiples remain sensitivity. Existing FY1 payout and BPS ROE formulas
remain unchanged; reported EPS does not silently become forward EPS. Preserve
price-blind BUSINESS_CORE and the single INVESTMENT_DECISION selection path.
Display source, period, inference and limitations in detailed and summary output.

## P3: offline acceptance

Use focused positive/negative boundary tests, the verified DEV36 baseline and
existing BG6/KR accepted inputs without altering originals. Reuse unchanged
official-validator DEV36 results; do not claim a new replay when it was not run. Distinguish
real-source input construction from synthetic model-proposal integration tests.
Measure actual rendered prompt UTF-8 bytes against the 512 KiB design gate;
do not increase the existing transport limit. No fresh model quality claim may
be based on a synthetic proposal or an unchanged stored response.

For new-policy proposals, keep the overall rationale at 320 characters and each
boundary rationale or invalidator at 160 characters (up to four invalidators).
Enforce the same limits in the response schema and semantic validator; never
truncate an accepted explanation. The B2 wire may omit nested subjects that
exactly equal its catalog subject. Keep all numeric values, references,
explanations and full sealed backend subjects. Unmarked legacy requests retain
their existing schema, input projection and deterministic results.

## P4 and P5: prepared, not executed in this change

After the candidate is frozen, apply the existing 24-symbol holdout protocol
without tuning on its results (P4), then run a separately authorized 4–6-symbol
real-model sample spanning official/provider/missing/contradictory inputs (P5).
Record source use, method declines, prices, current-price comparisons and actual
wording. Gate deployment on those observed results, not test counts alone.

Historical valuation and public investment-hypothesis Batch D remain excluded.
Keep CURRENT_MULTIPLES_ONLY_V1, Stock interpretation, private holding analysis,
technical/RR rules, operating pins, schedules and delivery settings unchanged.
This task authorizes local candidate edits, focused offline verification and Git
commits; finance/model calls, holdout financial reads, deployment and sending are
not part of this implementation.
