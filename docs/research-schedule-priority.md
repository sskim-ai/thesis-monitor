# Operating schedule priority before independent research

## Problem and implemented behavior

The old `standing_deadline()` kept only future triggers. At 08:10:01, an 08:10 regular task disappeared from its calendar even if launchd had not started that task. The research consumer could then take the shared lease before the regular task arrived.

Each configured trigger now creates a finite reservation. The shared lease continues to protect running processes. A reservation protects a scheduled task while its process is still starting. The consumer rechecks both the reservation and its research cutoff inside the existing lease, immediately before writing RUNNING and invoking the executor. If a latest request loses this opportunity during preflight, it remains QUEUED with no persisted cutoff/plan and no dispatch receipt. Its eventual dispatch freezes the actual current cutoff once.

Legacy calendar rows work without a policy migration: their reservation is 16,200 seconds, the existing regular campaign's outer timeout in `run_local_scheduled`. It is a compatibility fallback for the complete possible run, not an estimated launchd delay. An absent process or interrupted intent does not reserve the slot forever. Once its configured envelope ends, that occurrence expires; any process still holding the shared lease remains exclusive.

## Existing policy fields and optional additions

`protected_calendar` remains an array with `timezone`, `weekdays` (Python Monday=0), `hour` and `minute`. No job is installed by these fields. Optional fields are:

| Field | Meaning |
| --- | --- |
| `reservation_seconds` | Positive integer duration from each configured trigger. Defaults to the existing 16,200-second regular campaign envelope. Set the actual preparation/delivery envelope for each shorter job. |
| `kind: "regular"` and `market: "kr"` or `"us"` | Qualify the occurrence with the same `target_session()` used by the scheduled runner; closed or not-yet-completed sessions do not reserve a run. |
| `run_root` on a regular row | Absolute existing scheduled run root. Read its `market-YYYY-MM-DD/intent.json` and outer `terminal.json` to release a completed occurrence early. No files are created there. |
| `kind: "preopen"` and `market` | Check the existing exchange calendar for the opening date. Set its existing collection/delivery envelope with `reservation_seconds`. |
| `kind: "stock_screener"` | Descriptive scope; only the explicitly supplied calendar controls it. No inference of a recurring Stock schedule. |
| `dates` | Optional exact local ISO dates. Only those dates, intersected with the supplied weekdays, create occurrences. An empty list creates none; expired dates never become a new weekly recurrence. |

`protected_windows` keeps its existing exact zoned `starts_at` / `ends_at` intervals. Expired windows have no future effect. Invalid calendar dates, duration, timezone, hour or unzoned windows cannot silently disable protection.

For a regular row, early release requires the same session and market in the ordinary intent, no `one_shot_tag`, and a recognized closed outer terminal. Completed, partial and failed terminals all mean that this ordinary task is finished, not that its analysis was accepted. Missing, malformed, wrong-session and one-shot receipts do not release early. A `NO_RUN` record without a consumed scheduled session remains reserved until the finite end. The reader never changes intent, terminal, campaign, database or shared-lease files.

## Safe local configuration example

This fragment documents schema only. The run roots are placeholders. Codex must read the installed schedule and existing roots before merging actual values into the local policy; it must not install these times as a new schedule.

```json
{
  "protected_calendar": [
    {
      "timezone": "Asia/Seoul", "weekdays": [1, 2, 3, 4, 5], "hour": 8, "minute": 10,
      "kind": "regular", "market": "us", "reservation_seconds": 16200,
      "run_root": "/ABSOLUTE/EXISTING/US_RUN_ROOT"
    },
    {
      "timezone": "Asia/Seoul", "weekdays": [0, 1, 2, 3, 4], "hour": 16, "minute": 0,
      "kind": "regular", "market": "kr", "reservation_seconds": 16200,
      "run_root": "/ABSOLUTE/EXISTING/KR_RUN_ROOT"
    },
    {
      "timezone": "Asia/Seoul", "weekdays": [0, 1, 2, 3, 4], "hour": 7, "minute": 30,
      "kind": "preopen", "market": "kr", "reservation_seconds": 1200
    },
    {
      "timezone": "America/New_York", "weekdays": [0, 1, 2, 3, 4], "hour": 8, "minute": 30,
      "kind": "preopen", "market": "us", "reservation_seconds": 1800
    }
  ]
}
```

For Stock Screener, copy only the actually enabled dates/weekdays and the actual work envelope into a row or into existing exact windows. The delivered source does not contain its live schedule. This change does not assume that an observed dated 17:00 run continues on later dates.

## Codex adoption and verification

1. Keep new research dispatch paused while checking active worker/lease ownership. Apply the MCP patch to the matching `c7d0e2a8` source; do not replace the separately pinned regular engine.
2. Existing calendar policy works with the new bounded fallback. If adding typed rows/real roots, use the actual installed launchd entries and existing preopen window definitions; preserve the operating schedules, pins and NO_SEND. Do not blindly replace the entire local policy with this sample.
3. Inventory queued requests before a policy update. Existing policy hashes deliberately remain binding. Do not rewrite an already frozen request, silently discard its policy pin or resubmit COST/071280 to clear a queue. Do policy migration with the queue idle, or separately reconcile existing requests using their normal state paths before unpausing.
4. On the Mac's isolated fixtures, check due−1s, due, due+1s, delayed launch, an owned lease, current/old/failed terminal, an unclosed intent through expiry, an exchange holiday, New York DST, and dated Stock windows. Check the actual configured rows and readable run roots. Offline tests do not establish that the Mac policy contains those mappings.
5. Only after the complete release's operational acceptance should the existing dispatch-pause control be resumed. This source change does not perform that action, start financial/model calls, or replay a missed regular task.

No engine adapter, scheduler daemon or Stock collector changes are required for this reservation reader. The implementation uses the existing consumer, existing policy, existing regular receipts and existing shared lease.
