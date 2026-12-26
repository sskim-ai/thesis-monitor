"""Financial display context survives accepted-message reuse without analysis."""
from copy import deepcopy
from datetime import date, datetime, timezone
from types import SimpleNamespace

from app.services.investor_report_data import build_report_document
from app.services.investor_report_integration import (
    attach_stock_report_context, opening_report_context,
)


def _case():
    row = dict(ticker='EXAMPLE', status='COMPLETE', overall='BUY', economic='WAIT',
        holder='HOLD', action_class='WAIT', price='$100.00', rr='1.25배',
        valuation_metrics=[dict(metric='PER', value=12, provider='reported',
            metric_asof='2026-12-10', source_kind='PROVIDER_SNAPSHOT', reference_only=True)],
        preopen=dict(market='us', close=100, currency='USD', close_session='2026-12-11',
            current_scenario=dict(rr=1.25, stop=80, target=125)))
    message = dict(message_id='EXAMPLE', text='기존 승인 원문 그대로', NO_SEND=True,
        report_row=row, report_detail=dict(valuation_state='NEUTRAL',
            economic_reason='기존 신규 판단 근거', sections=[dict(section='valuation',
                row_id='valuation:PER', text='PER: 12배 · 참조 전용 · 가격 기준 2026-12-10')]))
    observations = [dict(ref_id='eps-' + role, observation=dict(metric='diluted_eps',
        value=value, unit='USD/shares', source_document_id='same-filing',
        current_prior_role=role, statement_basis='CONSOLIDATED', period_role='Q3',
        share_basis='diluted', period_start=f'{year}-07-01', period_end=f'{year}-09-30'))
        for role, year, value in [('current', 2026, 1.4), ('prior', 2025, 1.2)]]
    context = dict(market='us', kind='research', completed='2026-12-11',
        financial_contexts={'EXAMPLE': dict(core_input={'economic_context': {'observations': observations}},
            view={}, forward={})})
    return message, context


def test_fresh_research_message_retains_pairs_and_reference_valuation_on_saved_reuse():
    message, context = _case()
    before, original_context = deepcopy(message), deepcopy(context)
    attach_stock_report_context([message], context)
    assert {key: message[key] for key in before} == before
    assert context == original_context
    pair, = message['report_financial_pairs']
    assert pair['previous']['value'] == 1.2 and pair['current']['value'] == 1.4
    assert pair['unit'] == 'USD/shares' and pair['source_refs'] == ['eps-current', 'eps-prior']
    assert pair['change_pct'] is None
    per = message['report_valuation'][0]
    assert per['value'] == 12 and per['reference_only'] is True
    assert per['display'] == before['report_detail']['sections'][0]['text']
    # A later saved/research view has no raw financial inputs, and must still
    # show exactly the accepted display values and five independent judgments.
    document = build_report_document([message], report_context={k: context[k]
        for k in ('market', 'kind', 'completed')})
    stock, = document['stocks']
    assert stock['financial_pairs'] == message['report_financial_pairs']
    assert stock['valuation'] == message['report_valuation']
    assert stock['axes'] == dict(overall='BUY', valuation='NEUTRAL', new_buyer='WAIT', entry='WAIT', holder='HOLD')


def test_legacy_or_already_stored_display_metadata_is_never_inserted_or_replaced():
    message, context = _case()
    legacy = dict(message_id='EXAMPLE', text=message['text'], summary_row=deepcopy(message['report_row']))
    no_detail = dict(message_id='EXAMPLE', text=message['text'], report_row=deepcopy(message['report_row']))
    stored = dict(deepcopy(message), report_financial_pairs=[{'old': 'paired values'}],
        report_valuation=[{'old': 'valuation'}])
    before = deepcopy([legacy, no_detail, stored])
    attach_stock_report_context([legacy, no_detail, stored], context)
    assert [legacy, no_detail, stored] == before


def test_preopen_context_excludes_raw_quote_capture_and_reuses_financial_values():
    regular, context = _case()
    attach_stock_report_context([regular], context)
    now = datetime(2026, 12, 14, 13, tzinfo=timezone.utc)
    base = SimpleNamespace(generation_id='old-regular', session=date(2026, 12, 11), status='COMPLETE')
    window = SimpleNamespace(opening_session=date(2026, 12, 14), collection_end=now, base_session=base.session)
    class CaptureMustNotBeCopied:
        def __deepcopy__(self, memo):
            raise AssertionError('raw quote capture is not report data')
    sources = dict(quotes={'EXAMPLE': CaptureMustNotBeCopied()},
        market=[{'series': 'RAW_NOT_SELECTED', 'value': 999}],
        coverage=[dict(topic='quotes', provider='stored', status='CHECKED')])
    opening_context = opening_report_context('us', window, base, sources, now,
        SimpleNamespace(messages=[regular]))
    assert opening_context['opening_sources'] == {'coverage': sources['coverage']}
    compact = dict(message_id='EXAMPLE', text='장전 승인 원문', NO_SEND=True,
        report_row=deepcopy(regular['report_row']), report_opening=dict(confirmed=False,
            state='WAIT', action='대기', review='기존 정규 판단 유지', value=None))
    document = build_report_document([compact], report_context=opening_context)
    stock, = document['stocks']
    assert stock['financial_pairs'] == regular['report_financial_pairs']
    assert stock['valuation'] == regular['report_valuation']
    assert stock['decision_basis_session'] == '2026-12-11'
    assert stock['opening_observation'] is None
    assert document['original_messages'][0]['text'] == compact['text']
    assert document['regular_original_messages'][0]['text'] == regular['text']
