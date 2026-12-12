"""F02: accepted economic judgments survive a price-scope clarification."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from app.services.investor_display import DISPLAY_REVISION, REFINED_DISPLAY_REVISION
from app.services.judgment_price_scope_display import PREFIX, presentation_line
from app.services.regular_summary_presentation import bind_v7_detail_quotes, REGULAR_ACTION_SUMMARY_V7
from app.services.unified_snapshot_contract import digest


ROWS = json.loads((Path(__file__).parent/'fixtures/f02_retained_provider_scope.json').read_text())['rows']


@pytest.mark.parametrize('saved', ROWS, ids=lambda row: row['context']['ticker'])
def test_retained_provider_judgment_and_separate_quote_scope(saved):
    original = deepcopy(saved)
    line = presentation_line(**saved)
    assert line.startswith(PREFIX)
    assert '공급자 배수(PER·PBR' in line
    assert '가격 기준 동등성 미확인' in line
    assert ('완료종가 미확보' in line) is (not saved['completed_price_available'])
    assert '현재 진입은 별도 가격·손익비 판단' in line
    assert saved == original
    if saved['context']['ticker'] == 'GOOGL':
        assert saved['output']['new_buyer'] == 'ATTRACTIVE'
        assert saved['output']['valuation_context']['state'] == 'SUPPORTIVE'


@pytest.mark.parametrize('change', ['comparable', 'unknown_equivalence', 'uncited', 'unqualified', 'other_security'])
def test_caption_is_scoped_to_cited_eligible_provider_metrics(change):
    saved = deepcopy(ROWS[0])
    reference = saved['context']['provider_reference_context']
    if change == 'comparable':
        reference['quote_basis_comparable'] = True
    elif change == 'unknown_equivalence':
        reference.pop('quote_basis_comparable')
    elif change == 'uncited':
        saved['output']['valuation_context']['valuation_evidence_refs'] = []
    elif change == 'unqualified':
        for row in reference['economic_qualification']['decisions']:
            row['judgment_eligible'] = False
    else:
        reference['security_id'] = 'different-security'
    assert presentation_line(**saved) is None


def test_mixed_official_and_provider_context_names_only_provider_metrics():
    saved = ROWS[2]
    assert any('kr-forward-valuation:' in ref for ref in saved['output']['valuation_context']['valuation_evidence_refs'])
    line = presentation_line(**saved)
    assert '공급자 배수(PER·PBR)' in line
    assert 'fPER' not in line


def summary_context(revision):
    return dict(projection_version=REGULAR_ACTION_SUMMARY_V7, generation='retained',
        market_view=dict(display_revision=revision), stocks=dict(EXAMPLE={}))


def detail_message(line):
    text = '기업 방향: HOLD\n' + line + '\n경제적 신규 매력: ATTRACTIVE'
    return dict(message_id='EXAMPLE', generation_id='retained', plan_sha256='original-plan',
        content_sha256=digest(text), text=text,
        summary_row=dict(ticker='EXAMPLE', status='COMPLETE', plan_sha256='original-plan'))


def test_summary_copies_exact_bound_caption_only_for_new_revision():
    line = presentation_line(**ROWS[0])
    message = detail_message(line)
    original = deepcopy(message)
    result = bind_v7_detail_quotes(summary_context(REFINED_DISPLAY_REVISION), [message])
    quote = result['stocks']['EXAMPLE']['judgment_price_scope']
    assert quote['text'] == line
    assert quote['parent_plan_sha256'] == message['plan_sha256']
    assert quote['parent_content_sha256'] == message['content_sha256']
    assert 'judgment_price_scope' not in bind_v7_detail_quotes(summary_context(DISPLAY_REVISION), [message])['stocks']['EXAMPLE']
    assert message == original


@pytest.mark.parametrize('change', ['text_hash', 'plan_binding', 'duplicate_caption'])
def test_summary_does_not_keep_an_unbound_or_ambiguous_caption(change):
    line = presentation_line(**ROWS[0])
    message = detail_message(line)
    context = summary_context(REFINED_DISPLAY_REVISION)
    context['stocks']['EXAMPLE']['judgment_price_scope'] = dict(text='stale caption')
    if change == 'text_hash':
        message['text'] += ' changed'
    elif change == 'plan_binding':
        message['summary_row']['plan_sha256'] = 'wrong-plan'
    else:
        message['text'] += '\n' + line
        message['content_sha256'] = digest(message['text'])
    assert 'judgment_price_scope' not in bind_v7_detail_quotes(context, [message])['stocks']['EXAMPLE']
