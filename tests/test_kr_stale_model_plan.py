"""Changed mixed-limitation topology and renderer census only.

Synthetic planning cohorts do not grant live Source or model authority. The
upstream KR stale-only and exact-research admission guards remain unchanged.
"""
from dataclasses import replace

import pytest

from app.services.model_execution_plan import (
    CohortSubject, FrozenCohort, compile_model_plan, verify_mixed_render,
)
from app.services.unified_snapshot_contract import digest


def cohort(market):
    cutoff = '2026-12-08T06:00:00+00:00'
    subjects = ('NORMAL', 'STALE') if market == 'us' else ('123456', '654321')
    return FrozenCohort(run_id='synthetic-mixed-' + market, source_generation='synthetic-source-' + market,
        assessment_date='2026-12-08', effective_at=cutoff, cutoff=cutoff,
        subjects=tuple(CohortSubject(market, ticker, 'synthetic-security:' + ticker, cutoff,
            digest(ticker)) for ticker in subjects), source_owner_bindings=((market, digest('synthetic-owner')),),
        feature_scope_sha256=digest('synthetic-planning-scope'), limitation_subjects=(subjects[-1],))


def messages(plan, include_summary=True):
    market, subjects = next(iter(plan.cohort.market_subjects.items()))
    records = [dict(message_id='MARKET_' + market.upper(), generation_id=plan.cohort.run_id,
        text='synthetic market', NO_SEND=True)]
    if include_summary:
        records.append(dict(message_id='SUMMARY_' + market.upper(), generation_id=plan.cohort.run_id,
            text='synthetic summary', NO_SEND=True))
    receipts = {}
    for ticker in subjects:
        row = dict(message_id=ticker, generation_id=plan.cohort.run_id, text='synthetic ' + ticker, NO_SEND=True)
        if ticker in plan.cohort.limitation_subjects:
            row.update(decision_mode='UNKNOWN_LIMIT', plan_sha256=digest(ticker),
                limitation_decision_sha256=digest('synthetic limitation'))
            receipts[ticker] = dict(plan_sha256=row['plan_sha256'], content_sha256=digest(row['text']),
                decision_sha256=row['limitation_decision_sha256'])
        records.append(row)
    return records, receipts


@pytest.mark.parametrize('market', ['kr', 'us'])
def test_single_market_limit_keeps_roster_and_removes_only_limited_b_b2_slots(market):
    frozen = cohort(market)
    plan = compile_model_plan(frozen, topology='CANONICAL_PRODUCTION', batch_local_dependencies=True)
    regular = set(frozen.market_subjects[market]) - set(frozen.limitation_subjects)
    assert {ticker for slot in plan.slots if slot.stage in {'CORE', 'A'} for ticker in slot.subjects} == set(frozen.market_subjects[market])
    assert {ticker for slot in plan.slots if slot.stage == 'B' for ticker in slot.subjects} == regular
    assert {ticker for slot in plan.slots if slot.stage == 'B2' for ticker in slot.subjects} == regular
    output, receipts = messages(plan)
    verify_mixed_render(plan, output, receipts, include_summary=True)
    output[0]['message_id'] = 'MARKET_US' if market == 'kr' else 'MARKET_KR'
    with pytest.raises(ValueError, match='model_render_mixed_census'):
        verify_mixed_render(plan, output, receipts, include_summary=True)


def test_limitation_still_rejects_cross_market_cohort_and_unregistered_subject():
    frozen = cohort('kr')
    extra = CohortSubject('us', 'OTHER', 'synthetic-security:OTHER', frozen.cutoff, digest('OTHER'))
    with pytest.raises(ValueError, match='model_cohort_limitation_scope'):
        replace(frozen, subjects=(*frozen.subjects, extra),
            source_owner_bindings=(*frozen.source_owner_bindings, ('us', digest('synthetic-owner'))))
    with pytest.raises(ValueError, match='model_cohort_limitation_scope'):
        replace(frozen, limitation_subjects=('UNREGISTERED',))


def test_plain_kr_plan_serialization_remains_without_limitation_marker():
    plain = replace(cohort('kr'), limitation_subjects=())
    assert 'limitation_subjects' not in plain.to_dict()
    plan = compile_model_plan(plain, topology='CANONICAL_PRODUCTION')
    assert {slot.subjects[0] for slot in plan.slots if slot.stage == 'B2'} == set(plain.market_subjects['kr'])
