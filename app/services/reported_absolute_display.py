"""Cited reported amounts copied into a new detailed display plan only.

The accepted economic context selects the references. The unchanged Source
owns every value, period, unit and statement scope. Local numeric registration
binds the displayed copy without editing the original catalog or granting a
new business/valuation permission.
"""
from collections import OrderedDict
from math import isfinite

from app.services.numeric_semantic_registry import build_numeric_registry
from app.services.unified_snapshot_contract import digest


CONTRACT = 'cited-reported-absolute-display-v1'
PAIRED_CONTRACT = 'paired-reported-absolute-display-v1'
_SCOPE_LABELS = {
    'sec_companyfacts_entity_wide': 'SEC 회사 전체',
    'consolidated': '연결', 'separate': '별도', 'CFS': '연결', 'OFS': '별도',
}
_ORDER = {'operating_cashflow': 0, 'operating_cash_flow': 0,
          'ppe_capex_cash_outflow': 1, 'share_repurchases': 2, 'dividends': 3}
_CASHFLOW_METRICS = {'operating_cashflow', 'operating_cash_flow'}
_CAPEX_METRICS = {'ppe_capex_cash_outflow'}
_PAIR_OBSERVATION_KEYS = (
    'source_provider', 'source_document_id', 'filing_date',
    'period_start', 'period_end', 'period_kind', 'period_role',
    'current_prior_role', 'statement_basis', 'currency', 'unit',
)
_PAIR_RECORD_KEYS = (
    'canonical_company_id', 'canonical_security_id', 'ticker',
    'source_document_type', *_PAIR_OBSERVATION_KEYS,
)


def _same_observation(record, observation):
    for key, value in observation.items():
        if key == 'reported_per_share_context':
            proof = record.get('per_share_context') or {}
            if not isinstance(value, dict) or any(proof.get(k) != v for k, v in value.items()):
                return False
        elif key not in record or record[key] != value:
            return False
    return True


def numeric_bindings(context, cited_refs, source):
    """Return display-only fact/registry pairs for cited, exact Source copies.

    Missing, changed, unsupported or unreferenced observations produce no row.
    The caller's Source dictionaries and accepted model context stay untouched.
    """
    available = {row['ref_id']: row for row in context.get('economic_context', {}).get('observations', ())
                 if row.get('kind') == 'REPORTED_ABSOLUTE_CONTEXT_ONLY'}
    selected = [ref for ref in dict.fromkeys(cited_refs) if ref in available]
    if not selected:
        return []
    stocks = source.get('packet', {}).get('stocks') or ()
    if (len(stocks) != 1 or source.get('ticker') != context.get('ticker')
            or stocks[0].get('ticker') != context.get('ticker')
            or source.get('fresh_run_id') != context.get('source_generation')):
        return []
    records = (*source.get('projection', {}).get('fields', ()),
               *stocks[0].get('reported_absolute_context_fields', ()))
    by_ref = {}
    for row in records:
        ref = row.get('normalized_hash')
        if ref in selected:
            by_ref.setdefault(ref, []).append(row)
    result = []
    for ref in selected:
        candidates = by_ref.get(ref, ())
        if not candidates or any(row != candidates[0] for row in candidates):
            continue
        record = candidates[0]
        observation = available[ref].get('observation') or {}
        value, unit = record.get('value'), record.get('unit')
        if (record.get('ticker') != context['ticker']
                or record.get('canonical_security_id') != context.get('security_id')
                or record.get('context_eligible') is not True or record.get('quality_errors')
                or record.get('source_use') != 'ABSOLUTE_CONTEXT_ELIGIBLE'
                or ref != digest({k: v for k, v in record.items() if k != 'normalized_hash'})
                or not _same_observation(record, observation)
                or type(value) not in (int, float) or not isfinite(value)
                or not all(record.get(k) for k in ('period_start', 'period_end', 'period_kind',
                                                  'statement_basis', 'source_document_id', 'filing_date'))
                or record['statement_basis'] not in _SCOPE_LABELS):
            continue
        fact = dict(fact_id=ref, fact_type='reported_absolute_display', ticker=context['ticker'],
            as_of_date=record['period_end'], fields=dict(metric=record['metric'], value=value,
                unit=unit, currency=record.get('currency')),
            source_observation_sha256=ref, accepted_context_observation_sha256=digest(available[ref]),
            source_generation=source['fresh_run_id'], display_contract=CONTRACT,
            overall_direction_use=False, valuation_denominator_eligible=False)
        entries = build_numeric_registry([fact])
        if (len(entries) != 1 or not entries[0]['registered'] or not entries[0]['prose_allowed']
                or entries[0]['fact_id'] != ref or entries[0]['field_path'] != 'fields.value'
                or entries[0]['value'] != value or entries[0]['unit'] != unit
                or not entries[0].get('canonical_display_value')):
            continue
        result.append(dict(record=record, observation=available[ref], fact=fact, registry=entries[0]))
    return result


def _period_label(record):
    if record['period_kind'] == 'instant' or record.get('period_role') == 'point_in_time':
        return record['period_end'] + ' 시점'
    role = record.get('period_role')
    label = {'year_to_date_cumulative': '누적', 'reported_quarter_duration': '분기'}.get(role)
    if not label:
        label = '연간' if record.get('fiscal_period') == 'FY' and record.get('source_document_type') in {
            '10-K', '20-F', '40-F'} else '보고기간'
    return record['period_start'] + '~' + record['period_end'] + ' ' + label


def _paired_bindings(context, cited_bindings, source):
    """Find a single existing counterpart for each exact cited CFO/PPE amount.

    Both amounts must already occur in the accepted economic input and in the
    Source. This adds display evidence only; it does not add a model citation,
    combine cash-flow measures or choose between competing reported amounts.
    """
    observations = {}
    for row in context.get('economic_context', {}).get('observations', ()):
        if row.get('kind') == 'REPORTED_ABSOLUTE_CONTEXT_ONLY' and row.get('ref_id'):
            observations.setdefault(row['ref_id'], []).append(row)
    available = {item['fact']['fact_id']: item
                 for item in numeric_bindings(context, observations, source)}
    cited = {item['fact']['fact_id'] for item in cited_bindings}
    supplements = OrderedDict()
    for anchor in cited_bindings:
        record = anchor['record']
        metric = record.get('metric')
        target_metrics = (_CAPEX_METRICS if metric in _CASHFLOW_METRICS else
                          _CASHFLOW_METRICS if metric in _CAPEX_METRICS else ())
        if not target_metrics or not all(record.get(key) for key in _PAIR_RECORD_KEYS):
            continue
        anchor_rows = observations.get(anchor['fact']['fact_id'], ())
        if not anchor_rows or any(row != anchor_rows[0] for row in anchor_rows):
            continue
        # Count matching input candidates before validity filtering: a bad or
        # conflicting second candidate must not make the other look unique.
        candidates = [ref for ref, rows in observations.items() if any(
            row.get('observation', {}).get('metric') in target_metrics
            and all(row.get('observation', {}).get(key) == record.get(key)
                    for key in _PAIR_OBSERVATION_KEYS)
            for row in rows)]
        if len(candidates) != 1:
            continue
        ref = candidates[0]
        rows = observations[ref]
        counterpart = available.get(ref)
        if (ref in cited or counterpart is None
                or any(row != rows[0] for row in rows)
                or any(counterpart['record'].get(key) != record[key]
                       for key in _PAIR_RECORD_KEYS)):
            continue
        supplements.setdefault(ref, counterpart)
    return list(supplements.values())


def presentation_rows(context, cited_refs, source, *, include_paired=False):
    """Group equal-period/equal-scope amounts; perform no arithmetic.

    The default retains the original cited-only presentation. New display plans
    may explicitly include a same-filing counterpart, labelled as supplemental
    source evidence rather than a citation made by the model.
    """
    cited_bindings = numeric_bindings(context, cited_refs, source)
    supplements = _paired_bindings(context, cited_bindings, source) if include_paired else []
    supplemental_refs = {item['fact']['fact_id'] for item in supplements}
    groups = OrderedDict()
    for binding in (*cited_bindings, *supplements):
        record = binding['record']
        key = tuple(record.get(k) for k in ('period_start', 'period_end', 'period_kind', 'period_role',
            'statement_basis', 'source_document_id', 'filing_date', 'current_prior_role', 'currency', 'unit'))
        groups.setdefault(key, []).append(binding)
    result = []
    for bindings in groups.values():
        bindings = sorted(bindings, key=lambda item: (_ORDER.get(item['record']['metric'], 10),
                                                      item['record']['metric'], item['fact']['fact_id']))
        record = bindings[0]['record']
        refs = tuple(item['fact']['fact_id'] for item in bindings)
        def amount(item):
            return item['registry']['approved_labels'][0] + ' ' + item['registry']['canonical_display_value']
        added = [item for item in bindings if item['fact']['fact_id'] in supplemental_refs]
        if added:
            cited_amounts = [amount(item) for item in bindings
                             if item['fact']['fact_id'] not in supplemental_refs]
            amount_text = ('공시 비교 수치 · 모델 인용: ' + ' / '.join(cited_amounts)
                           + '\n같은 공시 보완: ' + ' / '.join(amount(item) for item in added))
        else:
            amount_text = '공시 인용 수치 · ' + ' / '.join(amount(item) for item in bindings)
        document = ' '.join(str(record[k]) for k in ('source_document_type', 'source_document_id') if record.get(k))
        text = (amount_text + '\n'
                + _period_label(record) + ' · ' + _SCOPE_LABELS[record['statement_basis']]
                + ' · ' + document + ' (공시 ' + record['filing_date'] + ')')
        hashes = []
        for item in bindings:
            hashes.extend((item['fact']['fact_id'], digest(item['observation']),
                           digest(item['fact']), digest(item['registry'])))
            if item['record'].get('raw_artifact_sha256'):
                hashes.append(item['record']['raw_artifact_sha256'])
        result.append(dict(key='cited-absolute-' + refs[0], text=text, source_refs=refs,
            source_hashes=tuple(dict.fromkeys(hashes)),
            numeric_keys=tuple(ref + ':fields.value' for ref in refs),
            formatting=PAIRED_CONTRACT if added else CONTRACT))
    return result
