"""Pure source-view and output-boundary helpers shared with proof callers."""
from collections.abc import Mapping
from copy import deepcopy
from app.services.unified_stock_acquisition import UNIVERSE as POPULATION
from app.services.canonical_monitoring_io import require

def _batch_topology(*, cohort=None, batch_size=3) -> list[dict[str, object]]:
    require(type(batch_size) is int and batch_size > 0, 'canonical_batch_size_invalid')
    if cohort is not None:
        from app.services.model_execution_plan import FrozenCohort
        require(type(cohort) is FrozenCohort, 'frozen_canonical_cohort_required')
    population = POPULATION if cohort is None else cohort.market_subjects
    rows: list[dict[str, object]] = []
    for market in (m for m in ('us', 'kr') if m in population):
        subjects = list(population[market])
        require(len(subjects) == len(set(subjects)), 'canonical_cohort_duplicate_subject')
        for offset in range(0, len(subjects), batch_size):
            rows.append(
                {
                    "market": market,
                    "batch": offset // batch_size + 1,
                    "subjects": subjects[offset : offset + batch_size],
                }
            )
    require(all([t for r in rows if r['market'] == m for t in r['subjects']] == list(ts)
                for m, ts in population.items()), 'canonical_batch_coverage_drift')
    return rows

def _source_context(ticker: str, row: Mapping[str, object]) -> dict[str, object]:
    metadata = deepcopy(list(row.get("decision_evidence") or ()))
    return {
        "ticker": ticker,
        "decision_evidence": deepcopy(metadata),
        "evidence_packets": [{"ticker": ticker, "evidence": deepcopy(metadata)}],
        "current_price": deepcopy(row.get("current_price")),
        "tactical_candidates": deepcopy(row.get("tactical_candidates") or []),
        "security_valuation_basis_state": deepcopy(row.get("security_valuation_basis_state") or {}),
    }

def pass_a_output_leak_scan(output: Mapping[str, object]) -> dict[str, object]:
    from app.services.pass_a_language_validation import scan_pass_a_output

    return scan_pass_a_output(output)
