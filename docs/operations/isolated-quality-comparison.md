# Isolated quality comparisons

This opt-in developer entry compares a completed NO_SEND analysis against the
current common engine. It is not a monitoring run, source recovery, scheduler,
MCP tool, or publication path. The default operating entrypoints do not call it.

## Modes

| Mode | Work | New model calls | Meaning |
|---|---|---:|---|
| `audit-export` | Check an exported review corpus and its archived hashes | 0 | A masked copy is never a live Source grant |
| `inspect` | Read exact Mac originals and bind the preserved snapshot, Source seal, stage results and model ledger | 0 | Inspection only; no dispatch authority |
| `RENDER` | Use archived accepted B2 inputs with the current pure common renderer and Summary V6 | 0 | Display comparison; old prompt markers and decisions stay old |
| `STAGE` | Use preserved Source, newly execute MARKET through the chosen stage, then stop | New prefix calls | A fresh-call prefix, not an old B2 request reaccepted as new |
| `FULL` | Use preserved Source and newly execute MARKET, CORE, A, B, B2, VALIDATE and RENDER | New common-engine calls | Full trial in a separate output directory |

`STAGE --through-stage B` calls MARKET/CORE/A/B anew. It does not call B2,
VALIDATE, RENDER or DELIVER. There is no automatic resume of an interrupted or
finished trial. Use the saved outputs to decide whether another trial is useful.
The code does not offer a B2-only mode that rewrites old CORE/A/B lineage.

On a current integrated schedule the default is MARKET → BUSINESS_CORE →
INVESTMENT_DECISION, with the same model binding, runtime profile and common
engine as regular analysis. A regular LIVE_REPORT_SEND configuration is read
only; trial Settings always set dry-run and disable live delivery. The actual
regular topology is required for ordinary comparisons; explicitly selected
experimental model/profile comparisons remain separately identified.

For a bounded preserved-Source comparison, use
`--mode STAGE --through-stage BUSINESS_CORE --first-attempt-cap 3`
with the intended three subjects. The common plan must contain exactly three
first-attempt slots in that prefix (one MARKET, two BUSINESS_CORE for the
approved cohort). The existing campaign ledger checks the cap and rejects
retries, singleton recovery and later stages before dispatch. A confirmed
timeout is recorded and ends that comparison; the common transport enforces
the bounded QC prompt ceiling of 512 KiB. No partial prefix is a bounded
success. These restrictions apply only to the explicitly bounded comparison,
not to scheduled analysis or ordinary research. No model override or resume
is allowed for a bounded comparison. Use the actual preserved originals,
review the intended request/schema against the baseline, and retain actual
wire evidence; the flag does not certify input comparability by itself.

## Preserved input and new execution identity

The original collection generation, assessment date, completed session, cutoff,
prices, Native indicators and data limitations remain historical. A new test ID,
model plan, invocation journal and current bounded local approval belong only to
the trial. The public Git commit is a code change source; it is not a Mac pin.
The candidate checkout and the unchanged operating configuration have distinct
identities in the trial receipt.

Source admission uses the existing packet/subject builders and the same common
execution/validation/render chain. It provides no financial collection,
registration, operating result database, delivery or order port. The trial
ledger enforces zero HTTP collection and zero operating database connections.
The installed queue/calendar may read their own coordination state without
becoming an investment-data acquisition.

Some original ownership and financial-projection envelopes contain HMACs tied
to the original Python process. Their old signatures are preserved. A scoped
historical reader admits only exact stock/envelope/fact values from a verified
completed origin, then uses the current canonical builder to check the same
semantic payload and the exact narrowing of its prepared view. It neither
replaces the old seals nor restores the old process's signing keys or dispatch
authority. The scope expires on exit and cannot be reused in another process
or thread. Ordinary operating verification remains unchanged outside this
explicit comparison scope.

Masked exports are useful for review and tests. Their `archived_sha256` is
different from the unmasked original hash when a value was removed. No function
replaces original pins with export pins or converts a failed old model response
into an accepted prerequisite.

## Mac execution

Use a separate clean candidate checkout and the existing working role's Python.
No operating pin, launchd schedule, MCP code, Stock setup or terminal service is
changed for this trial. Run `scripts/quality_comparison.py --help` for arguments.

1. `inspect --original-run ... --original-runtime ... --output ...` reads the
   unmasked Mac run. Exact research also supplies `--request-path`,
   `--stock-receipt` and `--common-transport`. Save these control files outside
   the source, model runtime, repository and all operating result roots.
2. `render --manifest ... --output-root ...` makes a zero-model display
   comparison. Unavailable or unselected messages remain explicitly labelled
   original text. A COMPLETE label means the requested scope was handled; it
   is not proof that every message was newly rendered.
3. `prepare-live` writes one local plan for `FULL` or `STAGE`, with the actual
   installed configuration, Consumer PID/policy, queue and explicit time window.
   This action does not run a model or install a schedule.
4. `preflight --configuration ... --configuration-sha256 ...` observes the
   installed Mac protections and verifies the archived semantic read, new Source
   admission and current model plan with zero model calls. It does not count as
   a model trial or a successful analysis.
5. `execute --configuration ... --configuration-sha256 ...
   --enable-model-calls` makes one attempt. It uses the same frozen local plan
   and rechecks the guards. An expired window is not postponed automatically.

The execution retains the existing shared lease in the model worker descendants.
The installed MCP calendar observes actual regular/preopen reservations, dynamic
Stock Daily/TOP100 state, Stock flock, Kiwoom Lane and the 20:00 master. The
installed queue's existing readers must observe no queued, active or unresolved
work before the trial begins. No STOP is cleared by this code.

After the official transport returns, the runner records observed model/HTTP
counts, pending work and worker cleanup. The parent shared lease is released
before final original-file rehashing and report generation. An unconfirmed
worker is never reported as cleaned up; existing descendant lease inheritance
and the shared model pacing state retain their normal protections. Unknown
accounting is recorded as unknown, not as zero calls.

The actual deadline is the earlier of the requested deadline and the protected
boundary minus the existing 30-second cleanup margin. Admission requires an
initial model/cleanup/finalization window, not the maximum duration of every
possible retry. Every invocation remains bounded by the common campaign timer.

The default model policy is the installed regular execution profile and
its existing binding. Ordinary trials preserve that profile’s runtime policy;
a bounded comparison uses no timeout retries. CLI internal retries remain zero. Model pacing uses the **existing host-wide**
`private-model-runtime/model-call-pacing` even though new artifacts live under
the separate test directory. An isolated output parent must not create its own
independent pacing history.

## Subject selection and missing originals

The default is the complete preserved cohort. `--subjects` is an explicit
subset; the original, selected and excluded subjects are all recorded. A subset
can change batch composition and is therefore disclosed in the comparison.
There is no automatic exclusion to manufacture a full-cohort PASS.

For the supplied December 10 corpus, the US analysis targets the December 9
New York completed session. WRD has an original UNKNOWN_LIMIT path and no
ordinary B2 result. Its exact local limitation seed was memory-only and is not
present in the supplied preserved artifacts. A full fourteen-subject model
trial must report the missing seed before model dispatch. An explicitly chosen
thirteen-subject ordinary cohort can be tried separately; its report retains
WRD as an excluded original limitation. RENDER can preserve the original WRD
limitation text without inventing a seed.

## Output and interpretation

A trial contains its intent, Source comparison provenance, common stage inputs,
schemas, raw responses, accepted outputs, timeout/worker receipts, campaign and
model invocation ledgers. The comparison writer pairs `(market, ticker, stage)`;
old recovery batch numbers do not become different companies. It writes JSON,
Markdown, complete before/after message text and UTF-8 diffs.

Reports state `HUMAN_REVIEW_PENDING`. A changed decision, more BUYs, a shorter
message or a higher numerical RR is not an automatic improvement. Review the
grounding of business/financial explanations, normalization and cash-flow
bridges, method-specific non-adoption reasons, economic WAIT release conditions,
actual obstacle/target roles, and HOLD/ADD/proactive REDUCE alternatives.

The outer terminal uses `QUALITY_FULL_COMPLETE_NO_SEND`,
`QUALITY_FULL_PARTIAL_NO_SEND` or `QUALITY_STAGE_COMPLETE_NO_SEND`; the common
engine status is recorded separately. A failure returns a nonzero CLI exit
code. Candidate Git commit/tree are checked before and after execution. These
trial statuses are never inserted in the operating result database.

All written results are private and outside Git. Failed trials retain their
evidence. No automatic rerun, source recollection, old-authority repair, result
publication or monitoring registration follows a failure.
