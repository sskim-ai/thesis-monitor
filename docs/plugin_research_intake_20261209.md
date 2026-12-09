# Research discovery and lossless Stock intake

This delta fixes two plugin boundaries: an unknown Request ID prevented
discovery of an existing research request, and a complete Stock Export could
exceed the MCP response size. It does not run research or change monitoring.

## Discover and admit one research request

`list_research_jobs(ticker, market, exchange, limit=25)` reads the current
private requests, states, and active dispatch receipt. It never writes or
repairs them. The three outcomes are:

- `ACTIVE_RESEARCH_FOUND`: an existing request is pending/running.
- `NO_ACTIVE_RESEARCH`: the observation is complete and no blocking request
  was found. This is an observation, not a reservation to dispatch.
- `RESEARCH_STATUS_UNAVAILABLE`: some relevant state or dispatch outcome
  cannot be established. This is not an empty queue or `NOT_STARTED`.

Each result includes `observation_complete`, full counts, a bounded list of
requests, and `truncated`. Existing request rows carry their actual Request ID
and exchange for `get_research_job_status`. Truncating the displayed list does
not truncate the search or hide blockers from admission.

`request_ticker_research` now serializes check/plan/create across processes for
one security. This short admission lock is separate from the financial shared
lease and worker lock. An active request with a different ID returns
`ACTIVE_RESEARCH_EXISTS`, `existing_request_id`, `existing_exchange`, and
`new_request_created=false`. A different context, cutoff or `request_fresh`
cannot bypass it. The original request remains immutable. Same-ID followups
retain their existing idempotency and selection conflict rules.

KRX/KOSPI/KOSDAQ labels of the same six-digit Korean security share the
admission key. Stored exchange/identity is not rewritten. US venues retain
their existing alias normalization and are not merged across exchanges.

An expired `RUNNING` request remains unresolved. An old unstarted fixed plan
stops blocking only when the existing execution gate reports expiry and no
active dispatch or generation witness exists. Latest deferred queue requests
are not expired by the lookup. No original status file is changed. Existing
standing PLAN remains read-only; legacy local-approval PLAN behavior remains.

Stock is optional for independent company research. No receipt is required
by this new admission boundary. An explicit user request for Stock linkage
must still be reported as unfulfilled if linkage fails.

## Relay a complete Export without changing V1

The Stock candidate supplies the same existing `export_thesis_technical`
method. A small Export remains the same OK wrapper and V1 object. Serialize
structured output with `JSON.stringify(value)` or
`json.dumps(value, ensure_ascii=False, separators=(',', ':'))` and use the
existing `accept_stock_chart_technical` tool.

A large Export returns `EXPORT_TRANSFER_REQUIRED`. Keep the original source
selector and request each zero-based `chunk_index` with the returned
`export_sha256`. Pass each entire chunk envelope as `chunk_json` to the new
`accept_stock_chart_technical_chunk` tool. Relay the actual tool objects in
code; do not print large base64 chunks, manually transcribe them, summarize
them, or reconstruct them from analysis text.

The transport contract is `SS_TO_TM_EXPORT_CHUNK_V1` and has exactly:

```
transport_version, export_sha256, export_bytes, chunk_index,
chunk_count, chunk_bytes, chunk_sha256, chunk_base64
```

Each raw chunk is 49,152 bytes except the final chunk. Its SHA, size, count,
index and canonical base64 are checked. Out-of-order or repeated identical
chunks are idempotent; conflicting/mixed chunks are rejected. Incomplete
transfers return `CHUNK_STORED`, `accepted=false`, and no receipt. Only a
complete length/hash-verified UTF-8 Export passing the original V1 validator
can return `TRANSFER_ACCEPTED` and a receipt. The exact wrapper and wire text
remain in the existing `.wire` preservation store. The transport hash and
canonical `handoff_sha256` are different concepts and must not be substituted.

The immutable `SS_TO_TM_TECHNICAL_V1` validator and Stock builder are unchanged.
The independent interpretation and holder context remain separate in
`TM_RESEARCH_CONTEXT_V1`. Intake, context binding, research admission and
completed B2 consumption are separate observed states.

## Size boundaries through the engine

Inline MCP/HTTP stays 128 KiB. A complete stored Export may be up to 8 MiB;
receipt metadata has a separate 4 KiB budget. The MCP and research engine
share the same `research_stock_transport_limits.py` file. Only Stock receipt
readback and the common research envelope opt into the larger bound.
Policy/catalog/state/request/control documents retain 2 MiB, and the non-Stock
portion of a common envelope also retains 2 MiB. Hash, V1, dispatch authority,
cutoff, Source, lease, timeout/retry and model prompt checks remain unchanged.

8 MiB is a custody/transport limit. It is not an increased B2 prompt budget.
`context.stock.evidence_ids` should identify the actual evidence selected for
the independent interpretation, not automatically copy every allowed ID into
the model input. All original evidence remains in the receipt; model evidence
selection and its existing prompt bound remain explicit.

## Verification and deployment

Run `scripts/smoke_plugin_handoff.py --report-dir <new-outside-directory>` from
the committed MCP candidate. It checks read-only discovery, simultaneous
different-ID admission, uncertainty, KR aliases, expiry, exact wire custody,
large Stock readback, and the public MCP interface without live calls.

The engine candidate has `scripts/smoke_stock_transport_engine.py` for the
actual stdin/private-file boundaries and existing dispatch guards. An offline
cross-codec check is provided as `scripts/verify_stock_thesis_transfer.py
--stock-module <verified-thesis_export_transport.py> --report <new-json>`.

Apply only these deltas to the actual private Mac MCP and research candidates.
Public Git commits are change provenance, not private operating pins. Update
the existing engine configuration pins and the single Consumer together via
the normal deployment process. Do not replace the regular/preopen checkout.

The Stock Git source and sealed MCP server are distinct. Use the Stock
repository's deterministic candidate installer and cold candidate smoke;
never overwrite the sealed server using an older Git server lacking Export.
Keep existing schedules, NO_SEND and shared resource policy. No test authorizes
new collection, research, registration, orders, STOP clearance or sending.
