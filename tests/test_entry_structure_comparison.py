"""Compare existing structures without changing price or eligibility owners."""
from copy import deepcopy

from app.services.entry_candidate_basis import assess_entry_candidates
from app.services.entry_structure_comparison import VERSION, build_context, compact_view
from app.services.entry_candidate_basis import selected_entry_scenario
from app.services.ohlcv_structure_service import StructureBar, _candidate_scenario, _entry_role
from app.services.unified_snapshot_contract import digest


DAY = '2026-12-09'


def zone(low, high, name, *, resistance=False, confirmed='2026-10-29'):
    role = 'resistance' if resistance else 'support'
    return dict(timeframe='daily', pivot_type='high' if resistance else 'low',
        pivot_dates=[confirmed], confirmation_bar=confirmed, zone_low=low, zone_high=high,
        strength='Strong', entry_role=role, entry_role_basis='ORIGINAL_' + role.upper(),
        source='price_structure_wave_fibonacci_v3', zone_id=name, price_anchor_refs=[name + ':pivot'])


def context_for(supports, others, *, price=115, currency='USD', denied=()):
    quote = dict(value=price, currency=currency, basis='adjusted_close', as_of=DAY,
                 ref_id='canonical:price:current')
    rows = [dict(ref_id=quote['ref_id'], label='current_price', as_of=DAY,
                statement=dict(current_price=price, currency=currency,
                               price_basis=quote['basis'], price_as_of=DAY)),
            dict(ref_id='canonical:chart:daily', label='chart_timeframe', as_of=DAY,
                 statement=dict(timeframe='daily', quality='available', currency=currency,
                                price_basis='adjusted', candle=dict(close=price)))]
    candidates = []
    for support, stop in supports:
        name, ref = support['zone_id'], 'canonical:chart:support:' + support['zone_id']
        scenario = _candidate_scenario(support, [s for s, _ in supports] + others, price, None,
                                      dict(available=True, price=stop, status='intact'), {})
        rows.append(dict(ref_id=ref, label='chart_support_zone', as_of=DAY,
                         statement=dict(support, currency=currency, entry_scenario=scenario)))
        candidates.append(dict(candidate_id=name, evidence_refs=[ref], low=support['zone_low'],
                               high=support['zone_high'], currency=currency))
    context = dict(ticker='EXAMPLE', current_price=quote,
        source_evidence_binding=dict(source_generation_id='source-generation'), decision_evidence=rows,
        r2_eligible_range_catalog=dict(tactical_candidates=candidates),
        source_use_projection=dict(source_permissions=[dict(ref_id=row['ref_id'],
            allowed_uses=[] if row['ref_id'].rsplit(':', 1)[-1] in denied else ['ENTRY']) for row in rows]))
    assessed = assess_entry_candidates(context, ticker='EXAMPLE', security_id='exact-security',
                                      source_generation_id='source-generation')
    subject = dict(ticker='EXAMPLE', security_id='exact-security',
        source_generation_id='source-generation', current_price=deepcopy(quote),
        selected_tactical_candidate=supports[0][0]['zone_id'], tactical_catalog=assessed,
        frozen_authority=dict(context=digest(context)))
    return context, subject


def test_congestion_is_not_current_overlap_and_does_not_change_selected_rr():
    support = zone(90, 115, 'wide')
    resistance = zone(105, 110, 'near', resistance=True)
    context, subject = context_for([(support, 85)], [resistance], price=100)
    before = deepcopy([context, subject])
    result = build_context(context, subject)
    row, = result['candidates']
    assert result['version'] == VERSION
    assert result['selection_reason'] == 'FROZEN_PASS_B_SELECTION_REASON_NOT_SUPPLIED'
    assert row['scenario']['band_overlap'] is True
    assert row['scenario']['current_overlap'] is False
    assert row['scenario']['current_target'] == 105
    assert row['scenario']['current_rr'] == 0.333333
    assert row['target_explanation']['role'] == 'FIRST_ELIGIBLE_RESISTANCE_LOWER_EDGE'
    assert [context, subject] == before


def test_old_resistance_with_observed_support_role_is_only_hypothetical_reapproach():
    support = zone(90, 95, 'wide')
    old = zone(105, 110, 'old', resistance=True, confirmed='2026-12-01')
    bars = [StructureBar(0, '2026-12-02', 110, 113, 109, 111),
            StructureBar(1, '2026-12-03', 111, 114, 109, 112)]
    old['entry_role'], old['entry_role_basis'] = _entry_role(old, bars, 115)
    assert old['entry_role'] == 'support'
    farther = zone(130, 135, 'farther', resistance=True)
    context, subject = context_for([(support, 85)], [old, farther])
    before = deepcopy([context, subject])
    row, = build_context(context, subject)['candidates']
    assert row['scenario']['current_target'] == 130
    assert row['scenario']['band_target'] == 105
    assert row['scenario']['band_target_assumption'] == 'HYPOTHETICAL_REAPPROACH'
    assert [context, subject] == before


def test_near_rejection_keeps_near_target_instead_of_a_better_distant_rr():
    support = zone(105, 112, 'selected')
    near = zone(116, 118, 'rejected-near', resistance=True)
    near['entry_role_basis'] = 'OBSERVED_RETEST:2026-12-08'
    farther = zone(140, 150, 'farther', resistance=True)
    context, subject = context_for([(support, 100)], [near, farther])
    before = deepcopy([context, subject])
    row, = build_context(context, subject)['candidates']
    assert row['scenario']['current_target'] == 116
    assert row['scenario']['current_rr'] == 0.066667
    assert row['scenario']['current_target_basis']['anchor_refs'] == ['rejected-near:pivot']
    assert row['scenario']['current_target_basis']['role_basis'] == 'OBSERVED_RETEST:2026-12-08'
    assert row['target_explanation']['execution_price_guaranteed'] is False
    assert [context, subject] == before


def test_competing_new_support_preserves_its_own_risk_and_excludes_denied_prices():
    older = zone(90, 95, 'older')
    newer = zone(110, 112, 'newer', confirmed='2026-12-08')
    denied = zone(113, 114, 'denied', confirmed='2026-12-09')
    target = zone(120, 125, 'target', resistance=True)
    context, subject = context_for([(older, 85), (newer, 109), (denied, 112)], [target],
                                   currency='KRW', denied=('denied',))
    before = deepcopy([context, subject])
    result = build_context(context, subject)
    original, alternative = result['candidates']
    assert result['selected_candidate_id'] == 'older'
    assert (original['selection'], alternative['selection']) == ('SELECTED', 'ALTERNATIVE')
    assert original['scenario']['invalidation'] == 85
    assert alternative['scenario']['invalidation'] == 109
    assert original['scenario']['current_rr'] == 0.166667
    assert alternative['scenario']['current_rr'] == 0.833333
    assert alternative['scenario']['confirmation_bar'] == '2026-12-08'
    rejected, = result['excluded_candidates']
    assert rejected['candidate_id'] == 'denied' and 'SUPPORT_ENTRY_DENIED' in rejected['failure_reasons']
    assert set(rejected) == {'candidate_id', 'evidence_refs', 'failure_reasons'}
    assert [context, subject] == before


def test_compact_provider_view_can_reconstruct_every_omitted_value_exactly():
    supports = [(zone(90, 95, 'older'), 85), (zone(110, 112, 'newer'), 109)]
    context, subject = context_for(supports, [zone(120, 125, 'target', resistance=True)])
    selected = selected_entry_scenario(context, subject['tactical_catalog'][0])
    full = dict(entry_structure_comparison=build_context(context, subject), selected_entry_scenario=selected)
    wire, removed = deepcopy(full), {}
    compact_view(wire, removed)
    assert len(wire['entry_structure_comparison']['candidates']) == 2
    original, alternative = wire['entry_structure_comparison']['candidates']
    assert original['scenario_path'] == '/selected_entry_scenario' and 'scenario' not in original
    assert original['price_context_path'] == '/entry_structure_comparison/reference_price'
    assert alternative['price_context_path'] == original['price_context_path']
    assert 'reference_price' not in alternative['scenario']
    rebuilt = deepcopy(wire)
    for index, candidate in enumerate(rebuilt['entry_structure_comparison']['candidates']):
        expected = full['entry_structure_comparison']['candidates'][index]
        if candidate.pop('scenario_path', None):
            candidate['scenario'] = {key: deepcopy(selected[key]) for key in expected['scenario']}
        if candidate.pop('price_context_path', None):
            quote = rebuilt['entry_structure_comparison']['reference_price']
            candidate.update(currency=quote['currency'], as_of=quote['as_of'], price_basis=quote['basis'])
            if 'reference_price' in expected['scenario']:
                candidate['scenario']['reference_price'] = quote['value']
    assert rebuilt == full
    assert len(removed) == 8 and all(reason.startswith('EXACT_COPY_OF_') for reason in removed.values())

    # No version marker or an unequal value means the original content stays.
    legacy = deepcopy(full)
    legacy['entry_structure_comparison']['version'] = 'legacy-version'
    before, legacy_removed = deepcopy(legacy), {}
    compact_view(legacy, legacy_removed)
    assert legacy == before and legacy_removed == {}
    unequal = deepcopy(full)
    unequal['entry_structure_comparison']['candidates'][0]['scenario']['current_rr'] = 99
    unequal['entry_structure_comparison']['candidates'][1]['currency'] = 'KRW'
    compact_view(unequal, {})
    first, second = unequal['entry_structure_comparison']['candidates']
    assert first['scenario']['current_rr'] == 99 and 'scenario_path' not in first
    assert second['currency'] == 'KRW' and 'price_context_path' not in second
    assert second['scenario']['reference_price'] == 115
