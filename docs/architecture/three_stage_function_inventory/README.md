# Three-stage analysis function inventory

Static import closure is a conservative superset, not a runtime call proof.

The JSON.gz and CSV list every parsed function/lambda under `app/` and `scripts/`, including legacy code.
The compressed JSON retains every import and call site without truncation; the CSV lists definitions and call counts.
The closure flag follows all static imports (including conditional/function-local imports).
It does not assert that every reachable function executes in one run.

## Counts

```json
{
  "files": 1258,
  "functions": 15904,
  "calls": 232168,
  "import_closure_modules": 641,
  "import_closure_functions": 7374,
  "unresolved_closure_calls": 82035,
  "parse_errors": 0
}
```

## Stage-to-module mapping

| Stage | Modules |
|---|---|
| ENTRY_AND_SOURCE | `app.jobs.unified_market_snapshot`, `app.jobs.exact_research`, `app.services.research_no_send_run`, `app.services.canonical_monitoring_owner`, `app.services.canonical_monitoring_source`, `app.services.canonical_source_replay`, `app.services.quality_comparison_origin`, `app.services.quality_comparison_owned_read`, `app.services.quality_comparison_run`, `scripts.quality_comparison` |
| MODEL_PLAN_AND_TRANSPORT | `app.services.analysis_topology`, `app.services.model_execution_plan`, `app.services.production_monitoring_session`, `app.services.production_runtime_bridge`, `app.services.integrated_monitoring_session`, `app.services.integrated_runtime`, `app.services.integrated_readback`, `app.services.production_model_transport`, `app.jobs.production_model_worker`, `app.services.model_timeout_retry` |
| MARKET | `scripts.m12ds_r4_r4_market` |
| BUSINESS_CORE | `app.services.integrated_business_core` |
| BACKEND_CALCULATION | `app.services.integrated_valuation_policy`, `app.services.valuation_method_owner`, `app.services.valuation_method_scenarios`, `app.services.canonical_monitoring_input`, `app.services.canonical_monitoring_domain`, `app.services.entry_structure_comparison` |
| INVESTMENT_DECISION | `app.services.integrated_investment_decision`, `app.services.new_buyer_input_owner`, `app.services.new_buyer_request_owner`, `app.services.new_buyer_v2_contract`, `app.services.new_buyer_v2_policy`, `app.services.new_buyer_compact_output` |
| VALIDATE_AND_RENDER | `app.services.integrated_render_receipt`, `app.services.production_message_renderer`, `app.services.production_b2_execution`, `app.services.detailed_stock_message_v2`, `app.services.monitoring_summary`, `app.services.regular_summary_compact`, `app.services.regular_summary_presentation`, `app.services.quality_comparison_render`, `app.services.quality_comparison_report` |

## Dynamic boundaries requiring runtime evidence

- **Prepared research:** `run_prepared_research / prepared session stage methods`. Runtime objects bind stage builders, validators and acceptors; AST import reachability does not prove dispatch.
- **Model transport:** `production_runtime_bridge / production_model_transport / production_model_worker`. Bound worker subprocess, approved slot and accepted predecessor hashes require runtime receipts.
- **Domain owner:** `ProductionMonitoringSession / canonical_monitoring_domain`. self.domain and stored factory callbacks are dynamic; function inventory retains their unresolved call sites.
- **Source owner:** `canonical_source_replay / quality_comparison_owned_read`. Actual owner instance, retained seal membership and file admission remain normal runtime checks.
- **Provider schema:** `new_buyer_request_owner / integrated_investment_decision`. The exact schema depends on admitted evidence and backend candidate catalog; static edges alone do not prove it.

## Parse status

Complete only when parse_errors is zero and all entry modules exist.
Unknown instance/callback resolution remains listed in `UNRESOLVED_CALLS.json.gz`.

## Reproducing the complete report

The complete CSV and compressed JSON are generated review artifacts, provided in the delivery package rather than stored as source files in Git. Run `python scripts/analysis_path_inventory.py` from this checkout to recreate them at this directory. The script parses source only; it performs no financial or model calls.
