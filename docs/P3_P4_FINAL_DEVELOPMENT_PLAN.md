# P3/P4 Final Development Plan (2026-12-13 KST)

This plan supersedes the remaining development scope in the December 13
consolidated work order. Earlier implementation, test, and production records
remain historical evidence. Start from regular/preopen `9ca9d4c6` and research
`9bbd7a1e`; their documentation successors do not change runtime code.

## Final Exclusions

| Excluded | Boundary retained |
| --- | --- |
| Historical valuation | Keep `CURRENT_MULTIPLES_ONLY_V1` and old saved-result compatibility. Do not develop historical multiple collection, reconstruction, display, or price derivation. Independently qualified current valuation methods are unaffected. |
| Batch D: user investment-hypothesis evaluation | Do not add hypothesis fields to MCP or `context_json`, extract hypotheses from private notes, or extend the hypothesis inputs, outputs, or validation of `BUSINESS_CORE` or `INVESTMENT_DECISION`. A user hypothesis is not a company-valuation input. |

Keep the existing Stock technical-data and independent-interpretation path and
private holder analysis, including cost basis and position size. Do not change
their existing evidence and privacy boundaries or recast old results as tested
public hypotheses.

## Batch B2: Official EPS/BPS

Use the existing filing per-share Owner and its current valuation and Security
Master bindings. Reuse the prior BG6, EVR, and Korean evidence. The primary-only
registered-share mapping is already implemented; do not replace or repeat it.
Change code only if exact evidence separates a generic defect from missing
source authority.

| Pending | Evidence and release condition |
| --- | --- |
| BG6 official TTM EPS | Companyfacts has four quarterly diluted EPS observations, but only the 2026 Q3 primary (`0001628280-26-068130`) matched in the retained acquisition inventory. Missing: 2025 10-K `0001628280-26-009842` (`bg-20251231.htm`), 2026 Q1 10-Q `0001628280-26-028235` (`bg-20260331.htm`), and 2026 Q2 10-Q `0001628280-26-050540` (`bg-20260630.htm`). Any new acquisition requires separate approval. Then verify reported standalone quarters, common share and dilution basis, filing availability at cutoff, accession, and original receipt binding before any TTM calculation. Do not infer EPS from a provider ratio. |
| BG6 official BPS | The Q3 primary shows USD 16,296M of parent equity at `c-6/f-248` and 192,142,343 Registered Shares at `c-25/f-380/f-479`, both at 2026-09-30. The two share occurrences are one fact, and the 2026-10-27 cover count is not a substitute. Require class-attributable common equity and documented preferred/other claims at the same instant. Matching dates or the absence of a preferred-share tag do not qualify these operands. Until proved, retain `COMMON_EQUITY_PREFERRED_ATTRIBUTION_UNRESOLVED` and `EQUITY_SHARE_CONTEXT_MISMATCH`. |

The BG6 denominators remain unqualified, not zero. Report missing evidence
separately from parser defects. Do not weaken Owner eligibility, add a ticker
exception, or alter old Source, acceptances, or terminals. If a generic fix is
proven, run only its changed boundary on retained BG6, EVR and KR evidence plus
focused negative fixtures, then commit the change separately per affected role.

## Final Integrated Quality Verification Preparation

1. Reuse the completed P0-P2, P3-01, Batch A/B and C evidence. Carry forward the
   existing EPS/BPS limitations if B2 remains blocked; a missing BG6 denominator
   does not block preparation or authorize a substitute value.
2. For a later approved verification run, pin the exact candidates and inputs.
   Select retained KR and US normal and limited cases and a private holder case.
   Verify Source/Owner and plan bindings, MARKET -> BUSINESS_CORE ->
   INVESTMENT_DECISION -> VALIDATE -> RENDER/HTML, and cold stored-result
   readback. Keep P2 financial pairs, merger scope and opposite evidence clear;
   keep conditional independent value distinct from technical entry, RR and
   holder action. Preserve old readback and report limitations honestly.
3. Check prompt UTF-8 bytes against the existing 512 KiB design limit, and the
   schema/plan binding against the unchanged transport policy. No rerun of
   conclusions from unchanged paths. Distinguish retained/fixture checks,
   observations from natural schedules, and new model results.
4. Keep current operating pins, four `LIVE_REPORT_SEND` schedules, MCP, Stock,
   research `NO_SEND`, and QC `DELIVER` blocking unchanged. Preserve shared
   leases, locks, pacing, and failure/no-retry protections. This plan authorizes
   no new financial/model calls, BG7, FULL QC, sends, or cutover.
