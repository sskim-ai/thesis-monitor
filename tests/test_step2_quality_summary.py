"""Focused Step 2 boundary checks; no provider/model/database calls."""
from types import SimpleNamespace
import pytest

from app.services.provider_native_technical import recent_completed_path
from app.services.monitoring_summary import summary_message, verify_summary_message
from app.services.analysis_report_service import telegram_render_parts
from app.services.detailed_stock_message_v2 import _buyer_action, _judgment_text, _price_wait_conditions


def test_recent_path_is_observed_not_recomputed():
    rows = [{'date':f'2026-10-{i:02d}','close':100+i,'volume':i*10,
             'indicators':{'RSI14':i,'MACD':None if i==15 else i/100,
                           'MACD_HIST':i/10,'VOLUME_RATIO_20':i/20}}
            for i in range(1,26)]
    period = SimpleNamespace(status='AVAILABLE',rows=rows,completed_as_of='2026-10-25',
        indicators=rows[-1]['indicators'],
        indicator_quality={'RSI14':'PROVIDER_NATIVE','MACD':'PROVIDER_NATIVE',
                           'MACD_HIST':'PROVIDER_NATIVE','VOLUME_RATIO_20':'PROVIDER_NATIVE'})
    got=recent_completed_path(period)
    assert got['dates']==[r['date'] for r in rows[-20:]]
    assert got['close']==[r['close'] for r in rows[-20:]]
    assert got['indicators']['MACD'][9] is None
    assert got['indicators']['VOLUME_RATIO_20']==[r['indicators']['VOLUME_RATIO_20'] for r in rows[-20:]]
    period.indicator_quality['RSI14']='UNAVAILABLE'
    assert 'RSI14' not in recent_completed_path(period)['indicators']
    period.completed_as_of='2026-10-24'
    assert recent_completed_path(period) is None


@pytest.mark.parametrize('state,quality,expected',[
    ('MIXED','SUPPORTED','조건부 신규 매수 검토 가능'),
    ('INSUFFICIENT','SUPPORTED','조건부 신규 매수 검토 가능 · 기술적 확인 필요'),
    ('ADVERSE','SUPPORTED','기술지표 개선 또는 확인 신호 대기'),
    ('SUPPORTIVE','BLOCKED','지지 이탈 구조 재검토'),
])
def test_technical_state_does_not_override_entry_quality(state,quality,expected):
    assert _buyer_action('ATTRACTIVE','INSIDE',quality,
        technical={'state':state,'change':'IMPROVING'})==expected


def _detail(ticker,gen):
    row=dict(ticker=ticker,status='COMPLETE',price='$10.00',overall='HOLD',holder='HOLD',
        economic='ATTRACTIVE',technical='혼재·개선',entry_quality='CAUTION',rr='1.00배',
        support='$9–$10',rr2='교집합 없음',economic_preferred='미산출',
        action='가격 조정 대기',action_class='WAIT',plan_sha256=ticker+'-plan')
    return dict(message_id=ticker,generation_id=gen,plan_sha256=row['plan_sha256'],summary_row=row)


def test_summary_partial_includes_omitted_and_separate_action_count():
    gen='test'; subjects=('AAA','TSM'); cutoff='2026-11-27T08:10:00+09:00'
    omitted={'TSM':{'status':'B2_UNISSUED_TIMEOUT'}}
    details=[_detail('AAA',gen)]
    summary=summary_message(market='us',generation=gen,subjects=subjects,messages=details,
        omitted=omitted,completed='2026-11-25',cutoff=cutoff)
    assert '신규매수 검토 가능 0' in summary['text']
    assert '기업·가격 매력 1' in summary['text']
    assert 'TSM — B2 타임아웃' in summary['text']
    messages=[dict(message_id='MARKET_US'),summary,*details]
    verify_summary_message(messages=messages,market='us',subjects=subjects,omitted=omitted,
        expected_cutoff=cutoff,expected_generation=gen,expected_completed='2026-11-25')
    with pytest.raises(ValueError):
        verify_summary_message(messages=messages,market='us',subjects=subjects,omitted=omitted,
            expected_cutoff='2026-11-28T08:10:00+09:00')
    summary['text']+=' 변경'
    with pytest.raises(ValueError):
        verify_summary_message(messages=messages,market='us',subjects=subjects,omitted=omitted)


def test_current_presentation_places_the_accepted_action_before_separate_financial_axes():
    row = _detail('AAA', 'test')
    row['summary_row'].update(action_first=True, invalidation='선택 지지 무효화선 8원 · 완료봉 조건')
    summary = summary_message(market='us', generation='test', subjects=['AAA'], messages=[row], omitted={},
        completed='2026-11-25', cutoff='2026-11-27T08:10:00+09:00')
    text = summary['text']
    assert (text.index('신규 · 가격 조정 대기') < text.index('종합 HOLD · 보유 HOLD')
            < text.index('지지 $9–$10 | RR2'))
    assert '선택 지지 무효화선 8원 · 완료봉 조건' in text
    verify_summary_message(messages=[{'message_id':'MARKET_US'}, summary, row],
                           market='us', subjects=['AAA'], omitted={})
    detail = _judgment_text(dict(directional_buy_score=6, overall_direction='HOLD', confidence='HIGH',
        holder='HOLDABLE', holder_reason='사업 논지를 점검합니다.'), dict(fundamental_attractiveness='ATTRACTIVE'),
        ('최종 신규매수 행동: 가격 조정 대기',), step2=True)
    assert detail.splitlines()[0] == '최종 신규매수 행동: 가격 조정 대기'
    assert '신규 매수자: ATTRACTIVE' in detail and '보유자: HOLD' in detail
    assert _price_wait_conditions(dict(classification='poor_chase', possible_current_barrier=9, current_rr=1.2)) == (
        '현재가 기준 손익비 불리 · 중간 장벽 역할 확인')


def test_concise_summary_groups_identical_limits_and_keeps_action_conditions_first():
    detail = _detail('AAA', 'run')
    row = detail['summary_row']
    row.update(action_first=True, summary_presentation='CONCISE_REASONS_V1',
        invalidation='선택 지지 무효화선 $8 · 완료봉 조건', rr='미산출', rr2=row['support'],
        fper_basis='공급자 FY1 fPER 12.50배')
    summary = summary_message(market='us', generation='run', subjects=['AAA'],
        messages=[detail], omitted={}, completed='2026-11-25', cutoff='2026-11-27T08:10:00+09:00')
    text = summary['text']
    assert (text.index('신규 · 가격 조정 대기') < text.index('보유 HOLD')
            < text.index(row['invalidation']) < text.index('지지·RR2 $9–$10')
            < text.index(row['fper_basis']))
    assert 'RR·경제 선호가 미산출' in text and text.count('$9–$10') == 1
    messages = [{'message_id': 'MARKET_US'}, summary, detail]
    verify_summary_message(messages=messages, market='us', subjects=['AAA'], omitted={})
    assert summary['summary_binding']['rows'] == [row]


@pytest.mark.parametrize('same_evidence, expected_occurrences', [(True, 1), (False, 2)])
def test_concise_summary_only_merges_identical_reasons_with_the_same_evidence(same_evidence, expected_occurrences):
    from app.services.detailed_stock_message_v2 import _economic_price_lines

    reason = '가격과 물량의 영향을 분리해 확인합니다.'
    metric = dict(family='PER', denominator=False, method='basic_eps', currency='USD', value='2.25',
        period_start='2025-01-01', period_end='2025-12-31', publication_date='2026-02-26',
        occurrence_ids=['eps-original'], evidence_refs=['receipt'])
    another_period = dict(metric, period_start='2024-01-01', period_end='2024-12-31')
    projection = dict(candidate=None, preferred_boundary='NONE', arithmetic_count=1, selectable_count=1,
        official_values=[metric, dict(metric), another_period], business=dict(reason=reason, evidence_refs=['business']),
        business_method_links={}, methods={'PER': dict(suitability='PRIMARY', reason=reason,
            evidence_refs=['business'] if same_evidence else ['method'])})
    earlier_print = '\n'.join(_economic_price_lines(projection, compact=True))
    concise_print = '\n'.join(_economic_price_lines(projection, compact=True, merge_summary_repeats=True))
    assert concise_print.count(reason) == expected_occurrences and earlier_print.count(reason) == 2
    assert concise_print.count('공시 기본 EPS $2.25') == 2 and earlier_print.count('공시 기본 EPS $2.25') == 3
    assert '2024-01-01~2024-12-31' in concise_print and '2025-01-01~2025-12-31' in concise_print


def test_concise_summary_keeps_archive_gaps_once_per_official_method():
    from app.services.detailed_stock_message_v2 import _economic_price_lines

    excluded = dict(denominator_status='NONPOSITIVE', history_status='INSUFFICIENT')
    projection = dict(candidate=None, preferred_boundary='NONE', arithmetic_count=0, selectable_count=0,
        official_values=[], business=None, methods={}, archive_outcome='HISTORICAL_DISTRIBUTION_INSUFFICIENT',
        inputs=dict(official=dict(PER=excluded), provider=dict(PER=excluded)),
        archive_history=dict(PER=dict(valid_weeks=1, target_weeks=5)),
        archive_method_status=dict(PER=dict(denominator='NONPOSITIVE', history='INSUFFICIENT',
            quote_comparable=None, candidates=0, method_review=None)))
    earlier = '\n'.join(_economic_price_lines(projection, compact=True))
    concise = '\n'.join(_economic_price_lines(projection, compact=True, merge_summary_repeats=True))
    assert '공식 PER 주당지표가 양수가 아님·역사배수 표본 부족' in earlier
    assert '공식 PER 주당지표가 양수가 아님' not in concise
    assert 'PER 공시·완료장 이력 유효 1/5주 · 현재 EPS 비양수 · 같은 방법의 유효 역사 표본 부족' in concise
    assert '공급자 PER 주당지표가 양수가 아님·역사배수 표본 부족' in concise


def test_concise_summary_hundred_rows_keep_every_subject_and_exact_telegram_parts():
    details = [_detail(f'S{i:03d}', 'run') for i in range(1, 101)]
    for detail in details:
        detail['summary_row'].update(action_first=True, summary_presentation='CONCISE_REASONS_V1',
            invalidation='선택 지지 무효화선 $8 · 완료봉 조건 📈', rr='미산출', support='미산출', rr2='미산출')
    subjects = [detail['message_id'] for detail in details]
    summary = summary_message(market='us', generation='run', subjects=subjects, messages=details,
        omitted={}, completed='2026-11-25', cutoff='2026-11-27T08:10:00+09:00')
    text = summary['text']
    parts = telegram_render_parts(text)
    assert len(parts) > 1 and max(len(part.encode('utf-16-le')) // 2 for part in parts) <= 4096
    assert ''.join(part.removeprefix(f'[{i}/{len(parts)}]\n') for i, part in enumerate(parts, 1)) == text
    assert text.count('RR·지지·RR2·경제 선호가 미산출') == 100
    assert all(f'{ticker} $10.00 | 신규' in text for ticker in subjects)
    verify_summary_message(messages=[{'message_id': 'MARKET_US'}, summary, *details],
        market='us', subjects=subjects, omitted={})


def test_telegram_long_preview_keeps_all_content_and_utf16_limit():
    lines=[f'종목{i} 📈 관찰 조건은 유지한다.' for i in range(900)]
    text='\n'.join(lines)
    parts=telegram_render_parts(text)
    assert len(parts)>1
    assert all(len(part.encode('utf-16-le'))//2<=4096 for part in parts)
    joined='\n'.join(part.split('\n',1)[1] for part in parts)
    assert all(line in joined for line in lines)
    assert telegram_render_parts('짧은 문안')==['짧은 문안']


def test_partition_preserves_original_delimiters_and_bullets():
    text = '  첫 줄  \n\n\n• ' + '길다 📈 ' * 2000 + '\n\n 끝  '
    parts = telegram_render_parts(text)
    assert len(parts) > 1
    assert ''.join(p.removeprefix(f'[{i}/{len(parts)}]\n')
                   for i, p in enumerate(parts, 1)) == text
    assert max(len(p.encode('utf-16-le')) // 2 for p in parts) <= 4096


@pytest.mark.parametrize('uses,denied,visible_date,owner', [
    (['CONTEXT'], [], '2026-11-26','005930'),
    (['ENTRY'], ['ENTRY'], '2026-11-26','005930'),
    (['ENTRY'], [], '2026-11-25','005930'),
    (['ENTRY'], [], '2026-11-26','000660'),
])
def test_display_does_not_grant_technical_flow(uses, denied, visible_date, owner, monkeypatch):
    from app.services import detailed_stock_message_service as svc
    stock = dict(ticker='005930',price_and_positioning=dict(supply=dict(
        canonical_security_id='KR:005930',as_of_date='2026-11-26')))
    src = dict(fresh_run_id='source',packet=dict(stocks=[stock]))
    ref = 'canonical:positioning:2026-11-26'
    ctx = dict(ticker='005930',valuation_context=dict(security_id='KR:005930'),
        decision_evidence=[dict(ref_id=ref,as_of=visible_date)],source_use_projection=dict(
            ticker=owner,source_generation_id='source',
            source_permissions=[dict(ref_id=ref,allowed_uses=uses,prohibited_uses=denied)]))
    monkeypatch.setattr(svc, '_kr_flow_rows', lambda *a: pytest.fail('used inadmissible registry rows'))
    assert svc.kr_flow_model_context(src,ticker='005930',market='kr',
        security_id='KR:005930',source_context=ctx)['status'] == 'UNAVAILABLE'


def test_us_published_fx_requires_existing_display_permission():
    from tests.test_market_display_view import fresh
    from app.services.market_display_plan import build_display_plan
    for missing in ((), ('USDKRW',)):
        result = fresh('us', missing_publications=missing)
        source, ctx = result['packet']['market_context'], result['context']
        plan = build_display_plan(source, market='us', assessment_date=result['packet']['assessment_date'],
            eligible_refs=ctx['request_eligible_refs'], display_view=result['views']['display'])
        rows = [r for r in plan.items if r.block_id=='fx' and r.status=='AVAILABLE']
        assert len(rows) == (0 if missing else 1)
        if rows:
            assert rows[0].fact_ids == ('market:fx:USDKRW',)
            assert [b.field_path for b in rows[0].bindings] == ['fields.value']
            assert rows[0].fact_ids[0] not in ctx['request_eligible_refs']


def test_summary_separates_realized_limit_from_timeout():
    gen='frozen'; subjects=('AAA','BBB','CCC')
    detail = _detail('AAA',gen)
    limit=dict(message_id='BBB',generation_id=gen,plan_sha256='limit-plan',
        summary_row=dict(ticker='BBB',status='UNKNOWN_LIMIT',price='미확보',plan_sha256='limit-plan'))
    omitted={'CCC':dict(status='B2_UNISSUED_TIMEOUT')}
    s=summary_message(market='us',generation=gen,subjects=subjects,messages=[detail,limit],
        omitted=omitted,completed='2026-11-25',cutoff='2026-11-27T08:10:00+09:00')
    verify_summary_message(messages=[dict(message_id='MARKET_US'),s,detail,limit],market='us',
        subjects=subjects,omitted=omitted,expected_completed='2026-11-25')
    assert [r['status'] for r in s['summary_binding']['rows']] == ['COMPLETE','UNKNOWN_LIMIT','B2_UNISSUED_TIMEOUT']


@pytest.mark.parametrize('market', ['kr', 'us'])
def test_summary_from_typed_synthetic_detail(market, monkeypatch):
    from tests.test_c44_renderer_replay import synthetic_renderer_case
    from app.services import production_message_renderer as renderer
    from app.services.vnext_execution_profile import SOL_HIGH_V1
    session,t,accepted,result,_ = synthetic_renderer_case(market)
    monkeypatch.setattr(renderer, 'stock_plan', lambda *_: accepted)
    message=renderer.stock_message(session,t,result,execution_profile=SOL_HIGH_V1,include_summary=True)
    row=message['summary_row']
    assert row['plan_sha256']==message['plan_sha256'] and row['ticker']==t
    assert row['overall']==accepted.decision['overall_direction']
    assert row['economic']==result['result']['output']['new_buyer_shadow']['new_buyer']
    assert row['action'] in message['text'] and row['status']=='COMPLETE'


@pytest.mark.parametrize('price,display', [(2.635,'$2.63'),(2.945,'$2.94')])
def test_current_reference_price_uses_original_registry_precision(price,display):
    from app.services.detailed_stock_message_service import reference_price_display
    from app.services.detailed_stock_message_v2 import _judgment_text
    decision=dict(directional_buy_score=5,overall_direction='HOLD',confidence='MEDIUM',
        holder='HOLDABLE',holder_reason='보유 근거')
    text=_judgment_text(decision,dict(fundamental_attractiveness='WAIT'),['조건 대기'],
        step2=True,price=SimpleNamespace(price=price,currency='USD'))
    assert reference_price_display(price,'USD') == display
    assert text.splitlines()[0] == '조건 대기'
    assert '기준가격: ' + display in text.splitlines()
