# Stock reference envelope capacity

This delta builds on the completed 2026-12-09 research quality release. A full
Stock receipt can now arrive via the MCP lossless chunk transport, so the exact
research stdin and preserved `COMMON_TRANSPORT.json` must carry it without
borrowing the ordinary control-document budget.

Only those two envelope reads use the shared bounded Stock transport limit.
Original handoff: 8 MiB; receipt metadata: 4 KiB; every other part of the
transport: existing 2 MiB. Ordinary policy, state, plan, request and dispatch
reads stay 2 MiB. The shared module is byte-identical to the MCP counterpart.

Existing V1/receipt/dispatch digests, authority, provider scopes, calendar,
Source, inherited lease and model guards remain. No Native indicators, model
prompt budgets, financial/model calls, timeout retries or decisions change.
The 8 MiB limit concerns preservation and transport; it does not authorize an
8 MiB B2 prompt or automatically select every stored evidence ID for the model.

Run after committing the actual private candidate:

```
python scripts/smoke_stock_transport_engine.py --report-dir <new-outside-directory>
```

The focused smoke exercises large stdin/private transport, separated size
budgets, original Stock hash rejection, and existing dispatch/validator guards.
Execution and Source entry are mocked; it performs no live research.

Apply this delta to the current private research engine, retain its quality
changes, then update the existing MCP common-engine pins using the resulting
private commit/tree/entry hash and policy. The public source commit is not the
Mac operating commit. Keep the regular/preopen pins and schedules unchanged.
