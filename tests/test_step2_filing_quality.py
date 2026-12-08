import json
from types import SimpleNamespace

import pytest

from app.services import new_buyer_request_owner
from app.services.accepted_calibration_message_service import _session_index_line
from app.services.bounded_financial_projection import _sec_context_fields, reported_filing_context
from app.services.canonical_monitoring_input import economic_context, pass_a_filing_context
from app.services.detailed_stock_message_v2 import _cited_filing_rows, _sentence_lines
from app.services.event_relevance_service import operating_headline_lead
from app.services.filing_excerpt_display import qualitative_filing_excerpt
from app.services.new_buyer_v2_contract import BUSINESS_METHOD_PROMPT_SUFFIX, DART_CONTRACT_CLAUSES_SUFFIX
from app.services.reported_filing_context import extract_filing, select_observations
from app.services.unified_snapshot_contract import digest


PLAN = dict(provider='sec_edgar', ticker='EXAMPLE', issuer='123', cutoff='2026-11-28',
            security=dict(canonical_company_id='issuer', canonical_security_id='security'))
FILING = dict(role='current', accessionNumber='0000000123-26-000001', filingDate='2026-11-03',
              reportDate='2026-09-30', form='10-Q', primaryDocument='q.htm')
RAW = b'''<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"
 xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:xbrldi="http://xbrl.org/2006/xbrldi"
 xmlns:ex="https://example.com/2026" xmlns:us-gaap="http://fasb.org/us-gaap/2026" xmlns:iso4217="http://www.xbrl.org/2003/iso4217">
 <ix:header><xbrli:context id="op"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">123</xbrli:identifier>
 <xbrli:segment><xbrldi:explicitmember dimension="us-gaap:StatementBusinessSegmentsAxis">ex:CloudMember</xbrldi:explicitmember>
 </xbrli:segment></xbrli:entity><xbrli:period><xbrli:startdate>2026-07-01</xbrli:startdate><xbrli:enddate>2026-09-30</xbrli:enddate>
 </xbrli:period></xbrli:context><xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit></ix:header>
 <p>Revenue increased primarily due to higher demand for hosted services.</p>
 <p>We expect our production capacity to increase after the new facility opens.</p>
 <p>The company delivered services under a new customer contract during the quarter.</p>
 <table><tr><td><ix:nonfraction name="us-gaap:Revenues" contextref="op" unitref="usd" scale="6">12.5</ix:nonfraction></td></tr></table>
 </html>'''


def source(raw=RAW):
    native = select_observations(*extract_filing(PLAN, FILING, 'q.htm', raw))
    stock = dict(ticker='EXAMPLE', reported_filing_context=native, fact_catalog=[
        dict(fact_id='earnings_comparison:example', fact_type='earnings_comparison', fields={'source_receipt':FILING['accessionNumber']})])
    return dict(ticker='EXAMPLE', packet={'stocks':[stock]}, projection={'fields':[]},
                valuation_view={'security_id':'security'}, selected_financial_owner=dict(
                    owner_type='direct_sec', issuer_identity='123', monitored_security='EXAMPLE',
                    selected_projection_sha256=digest({'fields':[]})))


def economy(view):
    return economic_context(view, dict(decision_evidence=[],source_use_projection={'source_permissions':[]}), {})


def test_filing_provenance_segment_units_and_management_voice():
    view = source()
    fields = economy(view)['observations']
    assert {r['observation'].get('classification') for r in fields} == {
        'MANAGEMENT_EXPLANATION', 'COMPANY_REPORTED_OBSERVATION', 'MANAGEMENT_OUTLOOK_OR_ESTIMATE', None}
    [segment] = [r for r in fields if r['kind']=='REPORTED_SEGMENT_CONTEXT_ONLY']
    assert (segment['observation']['value'],segment['observation']['currency'])==(12_500_000,'USD')
    assert segment['observation']['period_start']=='2026-07-01'
    assert segment['observation']['dimensions']=={'us-gaap:StatementBusinessSegmentsAxis':'ex:CloudMember'}
    assert economy(view)['relationships']==[]
    row, = _cited_filing_rows(dict(economic_context=economy(view)),
                             {'valuation_context':{'business_evidence_refs':[segment['ref_id']]}}, view)
    assert 'Cloud' in row.text and '12,500,000 USD' in row.text
    assert row.numeric_registry_keys==(segment['ref_id']+':fields.segment_revenue',)
    assert _cited_filing_rows(dict(economic_context=economy(view)),
                             {'valuation_context':{'business_evidence_refs':[]}},view)==[]


def test_numeric_excerpt_without_registered_amount_does_not_emit_a_caption_only():
    filing = source()
    native = next(row for row in filing['packet']['stocks'][0]['reported_filing_context']
                  if row['kind'] == 'FILING_EXCERPT_CONTEXT_ONLY')
    native['observation']['excerpt'] = '관리 계획상 45건입니다.'
    context = dict(economic_context=dict(observations=[native]))
    out = dict(valuation_context=dict(business_evidence_refs=[native['ref_id']]))
    assert _cited_filing_rows(context, out, filing) == []


def test_same_document_explanations_share_one_caption_and_keep_both_refs():
    extra = b'<p>Operating income increased primarily due to lower manufacturing costs.</p>'
    view = source(RAW.replace(b'</html>', extra + b'</html>'))
    observations = economy(view)['observations']
    refs = [row['ref_id'] for row in observations
            if row['observation'].get('classification') == 'MANAGEMENT_EXPLANATION']
    assert len(refs) == 2
    [row] = _cited_filing_rows(dict(economic_context=economy(view)),
        {'valuation_context': {'business_evidence_refs': refs}}, view)
    assert row.text.count('회사의 원인 설명 · q.htm') == 1
    assert all('“' + item['observation']['excerpt'] + '”' in row.text
               for item in observations if item['ref_id'] in refs)
    assert row.source_fact_ids == tuple(refs)
    assert row.source_hashes[:2] == tuple(refs)


def test_source_bound_management_cause_survives_an_unregistered_measure():
    paragraph = (b'<p>Cloud revenue increased by 18% due to higher shipments, partially offset by '
                 b'lower selling prices during the quarter ended September 30, 2026.</p>')
    view = source(RAW.replace(b'</html>', paragraph + b'</html>'))
    economic = economy(view)
    item = next(row for row in economic['observations'] if 'partially offset' in row['observation'].get('excerpt', ''))
    ref = item['ref_id']
    out = dict(valuation_context=dict(business_evidence_refs=[ref]), reason_evidence_refs=[ref])
    assert _cited_filing_rows(dict(economic_context=economic), out, view) == []
    context = dict(economic_context=economic, prompt_version=BUSINESS_METHOD_PROMPT_SUFFIX)
    [row] = _cited_filing_rows(context, out, view)
    assert '회사의 원인 설명' in row.text and '회사 설명 요지 · Cloud revenue increased' in row.text
    assert 'higher shipments, partially offset by lower selling prices' in row.text
    assert 'September 30, 2026' in row.text
    assert '18%' not in row.text and '“' not in row.text and not row.numeric_registry_keys
    assert row.source_fact_ids == (ref,)
    native = next(row for row in view['packet']['stocks'][0]['reported_filing_context'] if row['ref_id'] == ref)
    assert row.source_hashes == (ref, native['observation']['raw_artifact_sha256'])
    native['observation']['excerpt'] = native['observation']['excerpt'].replace('Cloud', 'Subsidiary')
    assert _cited_filing_rows(context, out, view) == []


@pytest.mark.parametrize('basis', [
    '계약 조건: 초기 지급금 및 판매 목표 달성 시 지급되는 마일스톤 합계',
    '계약조건: 계약금 및 개발 조건 충족 시 적용되는 단계별 마일스톤 총합',
])
def test_conditional_contract_total_keeps_terms_without_promoting_the_amount(basis):
    observation = dict(classification='CONTRACT_TERMS', source_document_id='filing',
        raw_artifact_sha256='a' * 64, excerpt=basis + ': 120억원',
        document='분기보고서', filing_date='2026-11-16', section='주요계약',
        report_end='2026-09-30', statement_basis='consolidated')
    ref = digest(observation)
    item = dict(kind='DART_BUSINESS_EXCERPT_CONTEXT_ONLY', ref_id=ref, observation=observation)
    filing = dict(packet={'stocks': [{'reported_filing_context': [item]}]})
    economic = dict(observations=[item])
    out = dict(valuation_context={'business_evidence_refs': [ref]})
    assert _cited_filing_rows(dict(economic_context=economic), out, filing) == []
    context = dict(economic_context=economic, prompt_version=BUSINESS_METHOD_PROMPT_SUFFIX)
    [row] = _cited_filing_rows(context, out, filing)
    assert basis + ' (금액 원문 참조)' in row.text
    assert all(value not in row.text for value in ('120억원', '수령액', '매출액', '“', '표시 보류'))
    assert row.source_fact_ids == (ref,) and ref in row.source_hashes and not row.numeric_registry_keys


@pytest.mark.parametrize('text', [
    '계약조건: 마일스톤 수령 금액 합계: 120억원',
    '계약조건: 개발 성공 시 적용되는 마일스톤 합계: 120억원, 해지 시 일부 반환',
    '계약조건: 판매 목표 달성 시 지급되는 마일스톤 합계: 120억원~150억원',
])
def test_contract_amount_without_complete_match_stays_unavailable(text):
    assert qualitative_filing_excerpt(text, dart=True, classification='CONTRACT_TERMS') is None


@pytest.mark.parametrize('amount, tail, label', [
    ('US$2,400,000', '상업화 시 로열티 별도. 허가가 나지 않으면 계약을 종료할 수 있다.', 'USD 금액'),
    ('USD 450,000', ', 로열티 별도 및 임상 미충족 시 해지 가능', 'USD 금액'),
    ('26억원', ', 해지 시 일부 반환', '금액'),
])
def test_preserve_all_qualitative_contract_conditions_in_new_display(amount, tail, label):
    terms = '계약조건: 초기 지급금 및 임상 기준 달성 시 마일스톤 합계'
    observation = dict(classification='CONTRACT_TERMS', source_document_id='filing',
        raw_artifact_sha256='a' * 64, excerpt=f'{terms}: {amount}{tail}',
        document='분기보고서', filing_date='2026-11-16', section='주요계약')
    ref = digest(observation)
    item = dict(kind='DART_BUSINESS_EXCERPT_CONTEXT_ONLY', ref_id=ref, observation=observation)
    source = dict(packet={'stocks': [{'reported_filing_context': [item]}]})
    context = dict(economic_context={'observations': [item]}, prompt_version=BUSINESS_METHOD_PROMPT_SUFFIX)
    out = dict(valuation_context={'business_evidence_refs': [ref]})
    prior, = _cited_filing_rows(context, out, source)
    assert '표시 보류' in prior.text
    context['prompt_version'] += DART_CONTRACT_CLAUSES_SUFFIX
    new, = _cited_filing_rows(context, out, source)
    assert terms + f' ({label} 원문 참조)' in new.text
    assert tail.lstrip(', ') in new.text
    assert not new.numeric_registry_keys and new.source_fact_ids == prior.source_fact_ids
    assert new.source_hashes == prior.source_hashes
    assert amount not in new.text and '표시 보류' not in new.text


@pytest.mark.parametrize('amount_and_tail', [
    '$750,000, 로열티 별도', 'US$0, 로열티 별도',
    'US$500,000~US$750,000', 'US$500,000, 로열티 2%',
    'US$500 million, 로열티 별도', 'US$500,000 및 26억원',
    'US$500,000, 별도 유로 금액과 합산',
])
def test_contract_partial_amount_range_or_mixed_unit_has_no_new_display(amount_and_tail):
    text = '계약조건: 계약금 및 성공 시 마일스톤 총합: ' + amount_and_tail
    assert qualitative_filing_excerpt(text, dart=True, classification='CONTRACT_TERMS',
        preserve_contract_clauses=True) is None


def test_same_filing_contract_terms_remain_with_their_own_caption():
    cases = [('AB1234', 91, 'US$2,000상업화 시 로열티 별도'),
             ('유통권', 125, '300억원, 계약 종료 시 일부 반환')]
    items = []
    for subject, line, terms in cases:
        observation = dict(classification='CONTRACT_TERMS', source_document_id='filing',
            raw_artifact_sha256='a'*64, contract_subject=subject, line=line,
            excerpt=('계약조건: 개발 기준 달성 시 마일스톤 합계: ' + terms
                     + ' / 개발진행경과: 임상 2상 시작: 23년 9월; 기대 기준 미충족: 25년 8월'),
            document='분기보고서', filing_date='2026-11-16', section='주요계약')
        items.append(dict(kind='DART_BUSINESS_EXCERPT_CONTEXT_ONLY', ref_id=digest(observation),
                          observation=observation))
    context = dict(economic_context={'observations': items},
                   prompt_version=BUSINESS_METHOD_PROMPT_SUFFIX + DART_CONTRACT_CLAUSES_SUFFIX)
    out = dict(valuation_context={'business_evidence_refs': [r['ref_id'] for r in items]})
    source = dict(packet={'stocks': [{'reported_filing_context': items}]})
    first, second = _cited_filing_rows(context, out, source)
    assert 'AB1234 · XML 91행' in first.text and '로열티 별도' in first.text
    assert '유통권 · XML 125행' in second.text and '일부 반환' in second.text
    assert '기대 기준 미충족: 25년 8월' in first.text
    assert '일부 반환' not in first.text and '로열티 별도' not in second.text
    assert first.source_fact_ids == (items[0]['ref_id'],) and second.source_fact_ids == (items[1]['ref_id'],)
    assert not first.numeric_registry_keys and not second.numeric_registry_keys


def test_contract_stage_short_year_does_not_authorize_counts():
    from app.services.filing_excerpt_display import ordinary_filing_quote

    assert not ordinary_filing_quote('개발진행경과: 25년 8월에 목표 30% 미충족',
                                    dart=True, preserve_period_labels=True, contract_stage=True)


@pytest.mark.parametrize('verb,label', [
    (b'remain in', '회사 설명 요지 · We expect production margins to remain within the stated range'),
    (b'exceed', '표시 보류'),
])
def test_outlook_range_is_not_converted_to_a_point_or_a_realized_observation(verb, label):
    paragraph = (b'<p>We expect production margins to ' + verb + b' the high 20% range until capacity '
                 b'expands, although the schedule depends on regulatory approval.</p>')
    view = source(RAW.replace(b'</html>', paragraph + b'</html>'))
    economic = economy(view)
    ref = next(row['ref_id'] for row in economic['observations']
               if 'high 20%' in row['observation'].get('excerpt', ''))
    context = dict(economic_context=economic, prompt_version=BUSINESS_METHOD_PROMPT_SUFFIX)
    [row] = _cited_filing_rows(context, {'valuation_context': {'business_evidence_refs': [ref]}}, view)
    assert '경영진 전망·계획 또는 추정' in row.text and label in row.text
    assert '20%' not in row.text
    if verb == b'remain in':
        assert 'although the schedule depends on regulatory approval.' in row.text
    assert row.source_fact_ids == (ref,) and not row.numeric_registry_keys


@pytest.mark.parametrize('old,new', [
    (b'>123</',b'>999</'), (b'2026-09-30',b'2025-09-30'),
    (b'StatementBusinessSegmentsAxis',b'StatementClassOfStockAxis'),
    (b'iso4217:USD',b'bad:USD'), (b'scale="6"',b'scale="600"'),
])
def test_unresolved_segment_amount_has_no_numeric_or_comparison_role(old,new):
    result=economy(source(RAW.replace(old,new)))
    assert not any(r['kind']=='REPORTED_SEGMENT_CONTEXT_ONLY' for r in result['observations'])
    assert not result['relationships']


def test_duplicate_or_conflicting_segment_occurrences_do_not_add():
    cell=RAW[RAW.index(b'<ix:nonfraction'):RAW.index(b'</ix:nonfraction>')+len(b'</ix:nonfraction>')]
    def amounts(extra):
        return [r for r in economy(source(RAW.replace(cell,cell+extra)))['observations'] if r['kind']=='REPORTED_SEGMENT_CONTEXT_ONLY']
    assert len(amounts(cell))==1
    assert amounts(cell.replace(b'12.5',b'17.5'))==[]


def test_equal_product_and_product_segment_intersection_keeps_one_value():
    context = RAW[RAW.index(b'<xbrli:context'):RAW.index(b'</xbrli:context>')+len(b'</xbrli:context>')]
    combined = context.replace(b'id="op"', b'id="both"').replace(b'</xbrli:segment>', (
        b'<xbrldi:explicitmember dimension="srt:ProductOrServiceAxis">ex:HostedProductMember</xbrldi:explicitmember>'
        b'</xbrli:segment>'))
    cell = RAW[RAW.index(b'<ix:nonfraction'):RAW.index(b'</ix:nonfraction>')+len(b'</ix:nonfraction>')]
    raw = RAW.replace(b'<html ', b'<html xmlns:srt="http://fasb.org/srt/2026" ').replace(
        context,context+combined).replace(cell,cell+cell.replace(b'contextref="op"',b'contextref="both"'))
    amounts = [r for r in economy(source(raw))['observations'] if r['kind']=='REPORTED_SEGMENT_CONTEXT_ONLY']
    assert len(amounts)==1 and len(amounts[0]['observation']['dimensions'])==1


def test_original_acquisition_selection_and_missing_capture(tmp_path):
    import hashlib
    sha=hashlib.sha256(RAW).hexdigest()
    (tmp_path/'raw.body').write_bytes(RAW)
    url='https://www.sec.gov/Archives/edgar/data/123/000000012326000001/q.htm'
    doc=dict(filing=FILING,artifact='raw.body',url=url)
    receipts=[dict(artifact='raw.body',raw_sha256=sha)]
    got=reported_filing_context(PLAN,dict(selected_filings=[FILING],documents=[doc]),tmp_path,receipts)
    assert got==source()['packet']['stocks'][0]['reported_filing_context']
    assert reported_filing_context(PLAN,dict(selected_filings=[],documents=[doc]),tmp_path,receipts)==[]
    with pytest.raises(ValueError,match='raw_receipt_hash'):
        reported_filing_context(PLAN,dict(selected_filings=[FILING],documents=[doc]),tmp_path,[dict(artifact='raw.body',raw_sha256='0'*64)])
    with pytest.raises(ValueError,match='SCOPE_DENIED'):
        reported_filing_context(PLAN,dict(selected_filings=[FILING],documents=[dict(doc,url=url.replace('/123/','/124/'))]),tmp_path,receipts)


def test_pass_a_needs_visible_archetype_parent_and_preserves_price_blindness():
    view=source(RAW.replace(b'</html>',b'<p>Our current price increased due to strong customer demand across all segments.</p></html>'))
    ref='canonical:earnings_comparison:example'
    final=dict(eligible_non_price_evidence=[dict(ref_id=ref)],source_use_projection={
        'source_permissions':[dict(ref_id=ref,allowed_uses=['PASS_A_ARCHETYPE'])]})
    assert pass_a_filing_context(view,final)
    assert 'current price' not in str(pass_a_filing_context(view,final))
    final['source_use_projection']['source_permissions'][0]['allowed_uses']=['CONTEXT']
    assert pass_a_filing_context(view,final)==[]
    view['selected_financial_owner']['bridge_receipt']={'scope':'issuer_business_only'}
    assert economy(view)['observations']==[]


def test_mismatched_registry_cannot_feed_model():
    view=source()
    segment=next(x for x in view['packet']['stocks'][0]['reported_filing_context'] if 'numeric_registry_entry' in x)
    segment['numeric_registry_entry']['value']+=1
    assert not any(r['kind']=='REPORTED_SEGMENT_CONTEXT_ONLY' for r in economy(view)['observations'])


def test_reported_eps_is_not_provider_ttm_or_a_price_grant():
    ref={'currency':'USD','direct':[dict(field='epsTTM',own_denominator_basis_resolved=False)]}
    row=dict(kind='REPORTED_ABSOLUTE_CONTEXT_ONLY',ref_id='eps-source',observation=dict(metric='diluted_eps',
        semantic='us-gaap:EarningsPerShareDiluted',unit='USD/shares',currency='USD',
        source_document_id='doc',period_start='2026-01-01',period_end='2026-09-30'))
    new_buyer_request_owner._link_reported_eps(ref,[row])
    assert ref['direct'][0]['reported_diluted_eps_context_refs']==['eps-source']
    assert ref['direct'][0]['period_equivalence'].startswith('NOT_ESTABLISHED')
    assert not ref['direct'][0]['own_denominator_basis_resolved']


def test_step2_companyfacts_fields_keep_original_context_consumers_and_units():
    occurrence = dict(accn=FILING['accessionNumber'], start='2026-07-01', end=FILING['reportDate'],
                      filed=FILING['filingDate'], form='10-Q', fy=2026, fp='Q3', val=3.25)
    raw = json.dumps(dict(cik=123, facts={'us-gaap':{'EarningsPerShareDiluted':{
        'units':{'USD/shares':[occurrence], 'USD':[occurrence]}}}})).encode()
    original, _ = _sec_context_fields(PLAN,FILING,raw,True)
    assert not original
    new, _ = _sec_context_fields(PLAN,FILING,raw,True,business_analysis_fields=True)
    good, = [r for r in new if r['context_eligible']]
    assert (good['metric'], good['value'], good['currency'], good['unit'], good['period_start']) == (
        'diluted_eps', 3.25, 'USD','USD/shares','2026-07-01')
    assert not good['direction_eligible'] and len(new)==2


def test_optional_unreadable_or_hidden_prose_never_supplies_an_observation():
    assert extract_filing(PLAN, FILING, 'q.htm', b'<![invalid [>') == ([], [])
    raw = b'<p style="display: none">Revenue increased primarily due to higher customer demand.</p>'
    assert select_observations(*extract_filing(PLAN, FILING, 'q.htm', raw)) == []


@pytest.mark.parametrize('title,expected',[
    ('Example (EX) Has Secured $32 Billion in Customer Commitments. Here is why', True),
    ('Governor to Break Ground on Example’s New Chip Plant',True),
    ('Example shares rise as Rival signs a supply contract',False),
    ('Example might sign a supply contract',False),
    ('Is Example a Buy After Rival Wins a Supply Contract?',False),
])
def test_news_is_a_subject_bound_followup(title,expected):
    assert operating_headline_lead(title,['Example','EX'])==expected


def test_market_session_direction_only_uses_displayed_index_returns():
    def item(label, value,block='indices',status='AVAILABLE'):
        return SimpleNamespace(block_id=block,status=status,label=label,
                               bindings=[SimpleNamespace(field_path='fields.return_pct',value=value)])
    plan=SimpleNamespace(items=[item('SPY',1),item('QQQ',-.5),item('IWM',0),item('VIX',-3,'macro'),item('X',1,status='UNAVAILABLE')])
    assert _session_index_line(plan)=='완료장 지수 흐름 · SPY 상승, QQQ 하락, IWM 보합'
    text='공시에서 고객 인도와 가동을 확인했다. '*35
    assert _sentence_lines(text).replace('\n',' ')==text
