"""Trading-session window and deterministic presentation for the NO_SEND job."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from app.services.market_session import (
    NEW_YORK,
    SEOUL,
    exchange_session_open,
    is_exchange_session_date,
    preceding_exchange_session_date,
)
from app.services.monitoring_summary import B2_OUTPUT_OMISSION_LABELS
from app.services.night_futures import night_comparison_label
from app.services.preopen_applicability import (
    assess_stock, confirmed_material_event, primary_context_label, retained_primary_context, timely_material_filing,
)
from app.services.preopen_retained_kis import KisOpeningQuote, SYNTHETIC
from app.services.preopen_summary import OpeningSummaryStock, _coverage_line, opening_stock_labels, render_opening_summary
from app.services.unified_snapshot_contract import digest


@dataclass(frozen=True)
class PreopenWindow:
    opening_session: date
    base_session: date
    collection_end: datetime
    delivery_end: datetime
    collection_start: datetime


def preopen_window(market: str, now: datetime) -> PreopenWindow | None:
    if now.utcoffset() is None:
        raise ValueError('preopen_aware_clock_required')
    zone, calendar = {'kr': (SEOUL, 'XKRX'), 'us': (NEW_YORK, 'XNYS')}[market]
    local = now.astimezone(zone)
    day = local.date()
    from app.services.monitoring_schedule import EFFECTIVE_KST_DATE, opening_times
    start, collection_end, delivery_end = opening_times(market, day)
    if not start <= local.time() < delivery_end or not is_exchange_session_date(calendar, day):
        return None
    opened = exchange_session_open(calendar, day)
    base = preceding_exchange_session_date(calendar, day)
    if opened is None or base is None:
        return None
    if market == 'kr' and day < EFFECTIVE_KST_DATE:
        opened = min(opened, datetime.combine(day, time(8), zone))
    delivery = min(datetime.combine(day, delivery_end, zone), opened)
    if local >= delivery:
        return None
    cutoff = min(datetime.combine(day, collection_end, zone), delivery - timedelta(minutes=5))
    return PreopenWindow(day, base, cutoff, delivery, datetime.combine(day, start, zone))


_BASE_STATUS = {
    'COMPLETE': '검증 완료', 'PARTIAL': '일부 종목 미완료', 'FAILED': '실패',
    'MISSING': '결과 없음', 'IN_PROGRESS': '진행 중 또는 종료 미확인',
    'CORRUPT': '저장 결과 확인 실패',
}


def _stock_coverage(sources):
    checked = {'NO_SIGNIFICANT_CHANGE'}
    return 'CHECKED' if all(
        any(r['topic'] == topic and r['status'] in checked for r in sources)
        and not any(r['topic'] == topic and r['status'] not in checked for r in sources)
        for topic in ('filings', 'news')
    ) else 'UNKNOWN'


def _event_line(event, cutoff, zone, zone_label, *, compact=False):
    published = event.get('published_at')
    date_text = event.get('published_date') or '시각 미확인'
    if isinstance(published, str):
        try:
            instant = datetime.fromisoformat(published)
        except ValueError:
            pass
        else:
            if instant.utcoffset() is not None:
                date_text = f'{instant.astimezone(zone):%Y-%m-%d %H:%M:%S} {zone_label}'
    official = event.get('official')
    provider = event.get('provider')
    source = {'sec_edgar': 'SEC', 'opendart': 'DART'}.get(provider, provider or '출처 미확인')
    if confirmed_material_event(event, cutoff):
        label = '중요 공식 변경 확인'
    elif label := primary_context_label(event):
        if event.get('incremental') != 'CONFIRMED':
            label += ' · 신규 여부 확인 필요'
    elif timely_material_filing(event, cutoff):
        label = '중요 유형 공시 접수 · 본문 확인 필요'
    elif official:
        label = '정정 공시 접수' if event.get('revision') else '공시 접수'
        label += ' · 본문 확인 필요'
        if event.get('timestamp_uncertain') or not published:
            label += ' · 발표시각 미확인'
        if event.get('incremental') != 'CONFIRMED':
            label += ' · 신규 여부 확인 필요'
    else:
        label = '보도 내용 확인 필요'
    reference = [source, date_text]
    if official and event.get('id'):
        reference.append(event['id'])
    if items := event.get('filing_items'):
        if compact:
            items = [item[:12] for item in items[:3]]
        reference.append('Item ' + ', '.join(items))
    title = event.get('filing_form') or event.get('title') or '제목 미확인'
    if compact and len(title) > 80:
        title = title[:79].rstrip() + '…'
    line = f"{label} · {title} ({' · '.join(reference)})"
    url = event.get('url')
    if official and url and (not compact or len(url) <= 180):
        line += '\n공식 원문 ' + url
    if retained_primary_context(event) and not compact:
        observations = event['document_review'].get('observations') or ()
        if observations:
            first = observations[0]
            label = {'MANAGEMENT_EXPLANATION': '회사 설명', 'MANAGEMENT_OUTLOOK_OR_ESTIMATE': '회사 전망',
                     'COMPANY_REPORTED_OBSERVATION': '회사 보고'}.get(first['classification'], '회사 공시')
            excerpt = first['excerpt']
            line += f'\n{label} · ' + (f'“{excerpt}”' if first['literal'] else f'요지 · {excerpt}')
    return line


def _news_coverage_line(coverage, *, clarify_scope=False):
    news = [row for row in coverage if row['topic'] == 'news']
    if not news:
        return None
    checked = sum(row['status'] in {'NO_SIGNIFICANT_CHANGE', 'HEADLINE_REVIEW'} for row in news)
    throttled = sum(row.get('reason') == 'HTTP_429' for row in news)
    skipped = sum(row.get('reason') == 'RATE_LIMITED' for row in news)
    partial = sum(row['status'] == 'PARTIAL' and row.get('reason') not in {'HTTP_429', 'RATE_LIMITED'}
                  for row in news)
    subjects = {row['ticker'] for row in news if row.get('ticker')}
    labels = ([_coverage_line(news, 'news', len(subjects), clarify_scope=True)]
              if clarify_scope and subjects else [f'뉴스 확인 {checked}/{len(news)}종목'])
    total = len(news)
    if clarify_scope and subjects:
        # V2 counts stocks throughout. Multiple providers for one stock must
        # not make the status totals exceed the unique-stock denominator.
        by_stock = defaultdict(list)
        for row in news:
            if row.get('ticker'):
                by_stock[row['ticker']].append(row)
        checked = throttled = skipped = partial = 0
        for records in by_stock.values():
            if all(row['status'] in {'NO_SIGNIFICANT_CHANGE', 'HEADLINE_REVIEW'} for row in records):
                checked += 1
            elif any(row.get('reason') == 'HTTP_429' for row in records):
                throttled += 1
            elif any(row.get('reason') == 'RATE_LIMITED' for row in records):
                skipped += 1
            elif any(row['status'] == 'PARTIAL' for row in records):
                partial += 1
        total = len(by_stock)
        if unbound := sum(not row.get('ticker') for row in news):
            labels.append(f'종목 미연결 자료 {unbound}개')
    labels.extend(f'{label} {count}' for label, count in (
        ('부분 확인', partial), ('HTTP 429', throttled), ('호출 제한으로 미조회', skipped),
        ('기타 미확인', total - checked - partial - throttled - skipped),
    ) if count)
    return ' · '.join(labels)


_MARKET_LABELS = {
    'BOK_BASE_RATE': '한국은행 기준금리', 'KR_GOVT_3Y': '국고채 3년', 'KR_GOVT_5Y': '국고채 5년',
    'KR_CORP_3Y_AA_MINUS': '회사채 3년물 AA- 수익률',
    'DTWEXBGS': '미국 광역 달러지수', 'KRX_KOSPI200_NIGHT_FUT': '코스피200 야간선물',
    'KRX_KOSDAQ150_NIGHT_FUT': '코스닥150 야간선물',
}
_COMPLETED_NIGHT_SCOPES = {'COMPLETED_KR_NIGHT', 'COMPLETED_KRX_NIGHT'}
_NIGHT_PERIOD_LABELS = {
    'COMPLETE': '완료', 'FINAL': '완료', 'IN_PROGRESS': '진행 중',
    'PARTIAL_PERIOD': '부분 기간', 'SAME_CONTRACT_PARTIAL_PERIOD': '부분 기간',
    'UNVERIFIED': '기간 미확인',
}


def _night_period_note(periods):
    return ' / '.join(f'{name} {_NIGHT_PERIOD_LABELS.get(periods.get(period), "미확인")}'
                      for period, name in (('W', '주봉'), ('M', '월봉'))) + ' 참고'


def _completed_night_market_line(obs, *, compact=False):
    label = _MARKET_LABELS.get(obs['series'], obs['series'])
    if obs.get('evidence_class') in {SYNTHETIC, 'SYNTHETIC'}:
        label = '합성 · ' + label
    elif obs.get('evidence_class') == 'RETAINED_EXCERPT':
        label = '보존 표본 · ' + label
    if obs.get('value') is not None:
        label += f" 종가 {obs['value']:,.2f}pt"
    provider = {'kis': '한투', 'kis_night_rest': '한투', 'krx_night_futures': 'KRX', 'krx': 'KRX'}.get(
        obs['provider'], obs['provider'])
    pct = obs.get('change_pct')
    reference_session = obs.get('comparison_reference_session')
    if compact:
        label += f" ({obs['night_end_date']} 완료)"
        if pct is not None and reference_session:
            label += f' · {night_comparison_label(reference_session)} {pct:+.2f}%'
        return label
    start = obs.get('session_start_at')
    end = obs.get('session_end_at')
    if start and end:
        start, end = (datetime.fromisoformat(value).astimezone(SEOUL) for value in (start, end))
        session = f'{start:%m/%d %H:%M}~{end:%m/%d %H:%M} KST'
    else:
        session = f"{obs['night_end_date']} KST"
    label += f" ({session} 완료 · {obs['contract_code']} · {provider})"
    if raw_day := obs.get('provider_raw_bas_dd'):
        label += f' · 공급자 표기일 {raw_day}'
    if pct is not None:
        baseline = obs.get('comparison_reference_price')
        price = f' {baseline:,.2f}pt' if baseline is not None else ''
        reference_date = obs.get('comparison_reference_date') or obs['regular_reference_date']
        reference = (f'같은 계약 직전 야간 종가({reference_date} 종료)' if reference_session == 'NIGHT'
                     else f'{reference_date} 같은 계약 주간 종가')
        label += f' · {reference}{price} 대비 {pct:+.2f}%'
    else:
        label += ' · 동일 계약 비교 종가 미확보'
    if periods := obs.get('period_statuses'):
        label += ' · ' + _night_period_note(periods)
    return label


def _market_line(obs):
    if obs.get('observation_scope') in _COMPLETED_NIGHT_SCOPES:
        return _completed_night_market_line(obs)
    label = _MARKET_LABELS.get(obs['series'], obs['series'])
    if obs['value'] is not None:
        unit = {'percent': '%', 'pct': '%', 'index': 'pt', 'usd_per_barrel': 'USD/배럴'}.get(obs['unit'], obs['unit'])
        label += f" {obs['value']}{'' if unit == '%' else ' '}{unit or ''}".rstrip()
    if obs.get('observation_scope') == 'CURRENT_FIXED_CONTRACT_TRADE':
        at = datetime.fromisoformat(obs['observation_timestamp']).astimezone(NEW_YORK)
        if obs.get('evidence_class') == SYNTHETIC:
            label = '합성 · ' + label
        return (label + f" ({at:%H:%M:%S} ET · {obs['exchange']} · {obs['provider']}"
                f" · 지연 {obs['latency_seconds']:g}초) · 동일계약 비교 미확보")
    label += f" ({obs['observed_date']} · {obs['provider']})"
    if obs.get('change_pct') is not None:
        label += f" · {obs['change_pct']:+.2f}%"
    if obs.get('change_bp') is not None:
        label += f" · {obs['change_bp']:+.1f}bp"
    if obs.get('previous_observed_date') and (
        obs.get('change_pct') is not None or obs.get('change_bp') is not None
    ):
        label += f" (비교일 {obs['previous_observed_date']})"
    if obs.get('observation_origin') == 'SAVED_REGULAR':
        label += ' · 저장된 관측'
    return label


def _price_line(price, zone, zone_label):
    observed = price.observed_at.astimezone(zone)
    fields = [f'장전 {price.value:f} {price.currency} ({observed:%H:%M:%S} {zone_label} · {price.source}'
              f' · 지연 {price.latency_seconds:f}초)']
    if price.raw_close_reference is not None:
        reference = price.raw_close_reference
        fields.append(f'{reference.session} 무조정 정규 종가 {reference.value:f} {price.currency} 대비 '
                      f'{price.close_change_pct:+.2f}% (권리변동 미반영 · 조정 차트 비교 보류)')
        fields.append(f'비교 기준 {price.comparison_as_of.astimezone(zone):%H:%M:%S} {zone_label}')
    elif price.close_change_pct is not None:
        fields.append(f'기준 종가 대비 {price.close_change_pct:+.2f}%')
    if price.rr_label is not None:
        scenario = '선택 지지 시나리오' if price.scenario == 'SUPPORT' else '기준가 시나리오'
        fields.append(f'{scenario} 참고 RR {price.rr_label}')
    relation = {'AT_OR_BELOW': '경제적 선호가 이내', 'ABOVE': '경제적 선호가 초과'}
    if price.preference_relation in relation:
        fields.append(relation[price.preference_relation] + ('(조건부)' if price.preference_conditional else ''))
    return ' · '.join(fields)


def _quote_from_capture(sources, coverage, ticker):
    """Accept only a typed observation bound to retained original receipt evidence."""
    quote = sources.get('quotes', {}).get(ticker)
    if not isinstance(quote, KisOpeningQuote) or quote.ticker != ticker:
        return None
    for row in coverage:
        if (row.get('topic') != 'quotes' or row.get('provider') != 'kis'
                or row.get('status') != 'OBSERVED' or not quote.matches_coverage(row)
                or row.get('security_id') != quote.security_id
                or row.get('raw_sha256') != quote.raw_sha256):
            continue
        if quote.transport == 'WEBSOCKET':
            ref = row.get('ws_receipt') or {}
            if (isinstance(ref, dict) and ref.get('receipt_sha256') == quote.receipt_sha256
                    and ref in sources.get('source_receipts', ())):
                return quote.comparison_input()
            continue
        if (quote.transport != 'REST' or quote.evidence_class not in {'PROVIDER_LIVE', SYNTHETIC}
                or not all(isinstance(pin, str) and len(pin) == 64 and
                           set(pin) <= set('0123456789abcdef')
                           for pin in (quote.raw_sha256, quote.receipt_sha256))):
            continue
        # A logical query or parsed value without the corresponding retained
        # HTTP body and receipt cannot establish a trade. Bind the typed output
        # back to the exact successful attempt, including distinct raw/receipt pins.
        refs = row.get('http_receipts') or ()
        capture = row.get('http_capture') or {}
        if not isinstance(refs, (tuple, list)) or not isinstance(capture, dict):
            continue
        matched_refs = [ref for ref in refs if isinstance(ref, dict)
                        and ref.get('receipt_sha256') == quote.receipt_sha256
                        and ref.get('receipt_path') == 'source/receipt-' + quote.receipt_sha256 + '.json'
                        and ref in sources.get('source_receipts', ())]
        if len(matched_refs) != 1 or capture.get('status') != 'ATTEMPTED':
            continue
        attempts = [attempt for attempt in capture.get('attempts', ()) if isinstance(attempt, dict)
                    and attempt.get('http_status') == 200 and attempt.get('receipt_status') == 'RETAINED'
                    and attempt.get('body_status') == 'RETAINED'
                    and attempt.get('receipt_sha256') == quote.receipt_sha256
                    and attempt.get('receipt_path') == matched_refs[0].get('receipt_path')
                    and attempt.get('raw_sha256') == quote.raw_sha256
                    and attempt.get('received_at') == quote.received_at.isoformat()
                    and attempt.get('body_path') == 'source/body-' + quote.raw_sha256 + '.bin']
        if len(attempts) == 1:
            return quote.comparison_input()
    return None


@dataclass(frozen=True)
class EffectiveView:
    messages: tuple
    rows: tuple
    supplements: dict
    metadata: dict


def validate_supplement_detail(market, base, ticker, detail):
    from app.services.monitoring_summary import summary_message
    from app.services.analysis_topology import LEGACY

    if (not base.is_current or base.status != 'PARTIAL'
            or base.terminal.get('child_binding', {}).get('analysis_topology', LEGACY) != LEGACY
            or base.omitted.get(ticker, {}).get('status') != 'B2_UNISSUED_TIMEOUT'
            or detail.get('message_id') != ticker or detail.get('generation_id') != base.generation_id
            or detail.get('status') != 'PASS' or detail.get('NO_SEND') is not True
            or detail.get('snapshot_sha256') != base.snapshot_pin
            or not detail.get('text') or detail.get('content_sha256') != digest(detail['text'])
            or not detail.get('plan_sha256') or detail.get('summary_row', {}).get('status') != 'COMPLETE'):
        raise ValueError('preopen_supplement_detail_drift')
    # Validate the rendered stock in isolation so a bad optional row cannot remove a peer.
    summary_message(market=market, generation=base.generation_id, subjects=[ticker], messages=[detail],
        omitted={}, completed=base.session.isoformat(), cutoff=base.terminal['child_binding']['cutoff'])


def effective_view(market, base, supplements):
    from app.services.monitoring_summary import (
        OMISSION_STATUSES, RECOVERY_OMISSION_LABELS, TIMEOUT_OMISSION_STATUSES,
        summary_message, summary_presentation, telegram_message_parts, verify_summary_message,
    )
    from app.services.preopen_base import _eligible_projection
    from app.services.analysis_topology import INTEGRATED, LEGACY

    messages, rows = base.messages, base.rows
    originals = {m['message_id']: m for m in messages}
    summary_id = 'SUMMARY_' + market.upper()
    prior = originals.get(summary_id)
    omitted = dict(base.omitted)
    accepted = {}
    statuses = {}
    integrated = base.terminal.get('child_binding', {}).get('analysis_topology', LEGACY) == INTEGRATED
    display_omissions = (OMISSION_STATUSES if integrated else
                        TIMEOUT_OMISSION_STATUSES | RECOVERY_OMISSION_LABELS.keys())
    for ticker, item in (supplements or {}).items():
        if (not base.is_current or not prior
                or omitted.get(ticker, {}).get('status') not in display_omissions
                or integrated and item.get('status') == 'RENDERED_COMPLETED'):
            continue
        statuses[ticker] = {k: item[k] for k in ('status', 'completed_at') if k in item}
        if isinstance(item.get('recovery'), dict):
            # Display only stage names; filesystem paths and backend execution
            # details are neither useful nor appropriate in a briefing.
            stage = item['recovery'].get('earliest_missing_stage')
            if stage in {'CORE', 'A', 'B', 'B2', 'BUSINESS_CORE', 'INVESTMENT_DECISION'}:
                statuses[ticker]['earliest_missing_stage'] = stage
        if item.get('status') != 'RENDERED_COMPLETED':
            continue
        try:
            validate_supplement_detail(market, base, ticker, item['message'])
            stamp = datetime.fromisoformat(item['completed_at'])
            if stamp.utcoffset() is None or stamp < base.cutoff:
                raise ValueError('preopen_supplement_timestamp')
        except (ValueError, TypeError, AttributeError, KeyError):
            statuses[ticker] = dict(status='RENDER_REJECTED')
            continue
        accepted[ticker] = item['message']
        del omitted[ticker]
    if accepted:
        details = [accepted[t] if t in accepted else originals[t] for t in base.subjects if t not in omitted]
        cutoff = base.terminal['child_binding']['cutoff']
        market_message = originals['MARKET_' + market.upper()]
        from app.services.regular_summary_presentation import supplement_regular_context

        effective_context = supplement_regular_context(prior['summary_binding'].get('regular_context'), accepted)
        summary = summary_message(market=market, generation=base.generation_id, subjects=base.subjects,
            messages=details, omitted=omitted, completed=base.session.isoformat(), cutoff=cutoff,
            market_message=market_message, presentation_version=summary_presentation(prior),
            regular_context=effective_context)
        summary.update(NO_SEND=True, telegram_parts=telegram_message_parts(summary))
        if 'snapshot_sha256' in prior:
            summary['snapshot_sha256'] = prior['snapshot_sha256']
        messages = (market_message, summary, *details)
        verify_summary_message(messages=messages, market=market, subjects=base.subjects, omitted=omitted,
            expected_cutoff=cutoff, expected_generation=base.generation_id,
            expected_completed=base.session.isoformat(), expected_presentation=summary_presentation(prior))
        rows = tuple(_eligible_projection(r, market, base.session) for r in summary['summary_binding']['rows'])
    current_summary = next((m for m in messages if m['message_id'] == summary_id), {})
    metadata = dict(base_completed=sum(r['status']=='COMPLETE' for r in base.rows),
        base_emitted=sum(t in originals for t in base.subjects), expected_subject_count=len(base.subjects),
        effective_completed=sum(r['status']=='COMPLETE' for r in rows),
        effective_emitted=sum(m['message_id'] in base.subjects for m in messages),
        effective_unissued=sorted(omitted), base_summary_sha256=prior.get('content_sha256') if prior else None,
        effective_summary_sha256=current_summary.get('content_sha256'), effective_messages_sha256=digest(messages),
        rendered_completed=len(accepted))
    if prior and (version := summary_presentation(prior)) is not None:
        metadata.update(base_summary_presentation_version=version,
                        effective_summary_presentation_version=summary_presentation(current_summary))
    return EffectiveView(messages, rows, statuses, metadata)


_SUPPLEMENT_STATUS = {
    'RENDERED_COMPLETED': 'B2 상세 문안 완료',
    'RENDER_REJECTED': '응답 수락 후 문안 검증 실패',
    'OUTCOME_UNKNOWN': '이전 시도의 결과 미확인',
    'LOCK_BUSY': '공유 작업 실행 중으로 보류',
    'INSUFFICIENT_PREPARATION_WINDOW': '수집 종료까지 준비 시간 부족',
    'BASE_REQUEST_CONTRACT_INCOMPATIBLE': '이전 분석 요청으로 보충할 수 없음',
    'BASE_RENDER_INPUT_UNAVAILABLE': '기존 문안 입력 미확보',
    'TIMEOUT': 'B2 시간 초과',
    'FAILED': 'B2 처리 실패',
    'TRANSPORT_TIMEOUT': 'B2 응답 시간 초과',
    'TRANSPORT_FAILURE': 'B2 호출 실패',
    'WORKER_GROUP_CLEANUP_UNCONFIRMED': '이전 보충 프로세스 종료 미확인으로 추가 호출 보류',
    'MODEL_BINDING_UNAVAILABLE': '모델 실행 조건 미확인',
    'CODE_PIN_UNAVAILABLE': '실행 코드와 설정 핀 일치 미확인',
    'MODEL_ENTITLEMENT_OR_QUOTA_UNAVAILABLE': '모델 이용 권한 또는 한도 미확보',
    'SUBSCRIPTION_QUOTA_ENTITLEMENT': '모델 구독 또는 사용 한도 제한',
    'MODEL_AUTHENTICATION_FAILED': '모델 인증 실패',
    'MODEL_WORKSPACE_MISMATCH': '모델 실행 계정 불일치',
    'COMMON_MODEL_FAILURE': '공통 모델 오류로 보류',
    'SEMANTIC_REJECT': 'B2 응답 검증 실패',
    'EARLIER_STAGE_CONTINUATION_UNAVAILABLE': '선행 분석부터 이어갈 실행 경로 미연결 · 보충 미실행',
    'B2_CONTINUATION_ADMISSION_UNAVAILABLE': '미실행 B2의 이어가기 조건 미확정 · 보충 미실행',
    'INTEGRATED_CONTINUATION_UNAVAILABLE': '통합 분석 미완료 · 장전 자동 보충 미실행',
    'BASE_REQUEST_EXECUTION_POLICY_MISMATCH': '기준본 모델의 실행 조건 미확보 · 보충 미실행',
}


def _supplement_line(info, base, zone, zone_label):
    status = info['status']
    label = _SUPPLEMENT_STATUS.get(status, '처리 보류 또는 실패 (' + status + ')')
    text = '장전 보충 · ' + label
    stage_labels = {'CORE': '기업 분석', 'A': '기업 분류', 'B': '가치·가격 판단', 'B2': '최종 판단',
                    'BUSINESS_CORE': '기업 분석', 'INVESTMENT_DECISION': '투자 판단'}
    if info.get('earliest_missing_stage') in stage_labels:
        text += ' · 첫 미완료 ' + stage_labels[info['earliest_missing_stage']]
    if status == 'RENDERED_COMPLETED':
        completed = datetime.fromisoformat(info['completed_at']).astimezone(zone)
        text += (f" · 완료 {completed:%m-%d %H:%M} {zone_label}"
                 f" · 원래 분석 기준 {base.cutoff.astimezone(zone):%m-%d %H:%M} {zone_label}")
    return text


_OPENING_UPDATE_LIMIT = 4
_STRUCTURE_CHANGES = {'STOP_REACHED', 'TARGET_REACHED', 'STRUCTURE_REVIEW'}


def _bound_holder_reason(row, detail):
    holder = row.get('holder')
    if holder not in {'REVIEW', 'REDUCE'} or not detail or detail.get('summary_row') != row:
        return None
    text = detail.get('text') or ''
    marker = f'\n보유자: {holder}\n'
    if detail.get('content_sha256') != digest(text) or text.count(marker) != 1:
        return None
    # Quote the accepted Step 2 holder rationale between its fixed fields.
    reason, end, _ = text.partition(marker)[2].partition('\n기준가격: ')
    if end and '\n\n' not in reason and 0 < len(reason) <= 350:
        reason = ' '.join(reason.split())
        if ((row.get('preopen') or {}).get('active_material_risk')
                and not (row.get('price_review') or {}).get('business')):
            # The accepted overall judgment can retain the specific business
            # risk and its offsets when the projected CORE explanation is absent.
            _, heading, judgment = text.partition('\n\n핵심 판단\n')
            paragraph, section_break, _ = judgment.partition('\n\n')
            if heading and section_break and 0 < len(paragraph) <= 180:
                return f"{reason} · 본 분석 위험 요지 · {' '.join(paragraph.split())}"
        return reason
    return None


def _summary_changes(events_by_stock, coverage, originals, detailed_events, cutoff, zone, zone_label, labels):
    official = defaultdict(list)
    headlines = defaultdict(list)

    def review_priority(event):
        if confirmed_material_event(event, cutoff):
            return 0
        if timely_material_filing(event, cutoff):
            return 1
        if event.get('official'):
            return 2 if event.get('material') else 3
        return 4

    for ticker, events in events_by_stock.items():
        name = labels.get(ticker, ticker)
        seen = set()
        for event in sorted(events, key=review_priority):
            key = ((event.get('provider'), event['id']) if event.get('id') else
                   (event.get('official'), event.get('title'), event.get('published_at')))
            if key in seen:
                continue
            seen.add(key)
            priority = review_priority(event)
            if priority == 4:
                headlines[ticker].append(event)
                continue
            in_detail = ticker in originals and event in detailed_events.get(ticker, ())
            # Even a metadata-only filing in the detail needs its form,
            # date and unresolved status in the brief. Keep its priority.
            entry = _event_line(event, cutoff, zone, zone_label, compact=True)
            if in_detail:
                entry = entry.split('\n', 1)[0] + ' · 상세 참조'
            elif ticker not in originals:
                entry += ' · 상세 미발행'
            if priority == 0:
                entry += ' · 기존 판단 적용 재검토'
            elif priority == 1:
                entry += ' · 공시 본문을 확인한 뒤 기존 판단의 적용 여부 재평가'
            official[priority].append(f'{name} · {entry}')
    lines = [line for priority in sorted(official) for line in dict.fromkeys(official[priority])]
    for ticker, news in headlines.items():
        name = labels.get(ticker, ticker)
        published = ticker in originals
        ranked = sorted(news, key=lambda event: (not (event.get('title') or '').strip(),
                                                event.get('incremental') != 'CONFIRMED'))
        for event in ranked[:1] if published else ranked:
            title = ' '.join((event.get('title') or '').split())
            entry = _event_line(dict(event, title=title), cutoff, zone, zone_label, compact=True)
            if event.get('incremental') == 'UNCONFIRMED':
                entry += ' · 신규 여부 확인 필요'
            if not published:
                entry += ' · 상세 미발행'
            elif len(ranked) > 1:
                entry += f' · 외 {len(ranked) - 1}건'
            lines.append(f'{name} · {entry}')
    unsupported = defaultdict(set)
    for record in coverage:
        if record.get('ticker') and record.get('unsupported_filing_forms'):
            unsupported[record['ticker']].update(record['unsupported_filing_forms'])
    lines.extend(f"{labels.get(ticker, ticker)} · 확인 범위 밖 SEC 공시 유형 {' / '.join(sorted(forms))}"
                 for ticker, forms in unsupported.items())
    return lines


PREOPEN_COMPACT_V1 = 'PREOPEN_COMPACT_V1'
PREOPEN_COMPACT_V2 = 'PREOPEN_COMPACT_V2'
PREOPEN_COMPACT_V3 = 'PREOPEN_COMPACT_V3'


def render_briefing(market, window, base, sources, generated_at, *, effective=None, roster=(),
                    presentation_version=None, display_revision=None, monitoring_roster_status=None):
    if presentation_version in {PREOPEN_COMPACT_V1, PREOPEN_COMPACT_V2, PREOPEN_COMPACT_V3}:
        from app.services.preopen_compact import render_compact_briefing
        return render_compact_briefing(market, window, base, sources, generated_at,
                                       effective=effective, roster=roster,
                                       presentation_version=presentation_version, display_revision=display_revision,
                                       monitoring_roster_status=monitoring_roster_status)
    if display_revision is not None:
        raise ValueError('preopen_display_revision')
    if presentation_version is not None:
        raise ValueError('preopen_presentation_version_unknown')
    country = '한국' if market == 'kr' else '미국'
    zone = SEOUL if market == 'kr' else NEW_YORK
    zone_label = 'KST' if market == 'kr' else 'ET'
    market_id = 'MARKET_' + market.upper()
    summary_id = 'SUMMARY_' + market.upper()
    original_base = {m['message_id']: m for m in base.messages}
    details = effective.messages if effective else base.messages
    originals = {m['message_id']: m for m in details}
    coverage = sources['coverage']
    by_ticker = defaultdict(list)
    for record in coverage:
        if ticker := record.get('ticker'):
            by_ticker[ticker].append(record)
    rows = effective.rows if effective else base.rows
    supplements = effective.supplements if effective else {}
    market_lines = [
        f'[{country} 장전 브리핑] 개장일 {window.opening_session} · '
        f'{generated_at.astimezone(zone):%H:%M} {zone_label}',
        f'직전 완료장 {window.base_session} 본 분석 · {_BASE_STATUS[base.status]}',
    ]
    if base.session is not None and not base.is_current:
        market_lines.append(f'아래 본 분석은 {base.session} 기준 이전 참고 자료입니다.')
    if base.cutoff is not None:
        market_lines.append(f'본 분석 자료 기준 {base.cutoff.astimezone(zone):%Y-%m-%d %H:%M} {zone_label}')
    completed_night = [obs for obs in sources['market']
                        if obs.get('observation_scope') in _COMPLETED_NIGHT_SCOPES]
    missing_night = []
    for obs in coverage:
        if obs.get('reason') == 'ELIGIBLE_COMPLETED_NIGHT_UNAVAILABLE' and obs.get('series') in _MARKET_LABELS:
            missing_night.append(_MARKET_LABELS[obs['series']] + ' 완료 종가 자료 부족')
            if periods := obs.get('period_statuses'):
                missing_night[-1] += ' · ' + _night_period_note(periods)
    market_lines.extend(_market_line(obs) for obs in sources['market'])
    market_lines.extend(missing_night)
    if any(obs.get('observation_origin') == 'OPENING_HTTP' for obs in sources['market']):
        market_lines.append(f'장전 조회 종료 {min(generated_at, window.collection_end).astimezone(zone):%H:%M} {zone_label}')
    if not sources['market']:
        market_lines.append('장전 추가 시장 관측 미확보')

    observed_prices = synthetic_prices = 0
    overlays = {}
    detailed_events = {}
    summary_stocks = []
    new_review_lines = []
    cutoff = min(window.collection_end, generated_at)
    from app.services.preopen_regular_close import regular_close_references
    quotes = {row['ticker']: _quote_from_capture(sources, by_ticker[row['ticker']], row['ticker'])
              for row in rows}
    raw_refs = regular_close_references(base, window=window, rows=rows, quotes=quotes, cutoff=cutoff)
    for row in rows:
        ticker = row['ticker']
        if row['status'] == 'LEGACY':
            summary_stocks.append(OpeningSummaryStock(row))
            overlays[ticker] = (f'{ticker} · 기준 {base.session} 원문 참고\n'
                                '오늘 · 저장된 가격 비교 자료 미확보')
            continue
        events = sorted(sources['events'].get(ticker, ()), key=lambda event: (
            not confirmed_material_event(event, cutoff), not timely_material_filing(event, cutoff),
            not event.get('official'), not event.get('material'),
        ))
        quote = quotes[ticker]
        result = assess_stock(
            row, opening_session=window.opening_session,
            cutoff=cutoff, events=events,
            coverage=_stock_coverage(by_ticker[ticker]),
            quote=quote, prior_reference=not base.is_current, raw_reference=raw_refs.get(ticker),
        )
        observed_prices += result.price.confirmed
        synthetic = result.price.confirmed and bool(quote and quote.get('evidence_class') == SYNTHETIC)
        synthetic_prices += synthetic
        supplement = _supplement_line(supplements[ticker], base, zone, zone_label) if ticker in supplements else None
        price_line = _price_line(result.price, zone, zone_label) if result.price.confirmed else None
        holder_reason = _bound_holder_reason(row, originals.get(ticker))
        summary_stocks.append(OpeningSummaryStock(row, result, price_line, synthetic, supplement, holder_reason))
        state = result.state
        output_omission = B2_OUTPUT_OMISSION_LABELS.get(row['status'])
        if row['status'].endswith('_UNISSUED_TIMEOUT'):
            state = '본 분석 시간 초과 · 상세 미완료'
        elif output_omission:
            state = f'본 분석 {output_omission} · 상세 미완료'
        lines = [f'{ticker} · {state}']
        if supplement:
            lines.append(supplement)
        if price_line:
            lines.append(price_line)
        lines.append(f'오늘 · {result.action}')
        unsupported_forms = sorted({form for record in by_ticker[ticker]
                                    for form in record.get('unsupported_filing_forms', ())})
        unsupported = ('확인 범위 밖 SEC 공시 유형 · ' + ', '.join(unsupported_forms) if unsupported_forms else '')
        official_material = next((event for event in events if event.get('official') and event.get('material')), None)
        actual_change = official_material and confirmed_material_event(official_material, cutoff)
        material_filing = official_material and timely_material_filing(official_material, cutoff)
        structure_change = result.price.status in _STRUCTURE_CHANGES
        if base.is_current and row['status'] == 'COMPLETE' and (material_filing or structure_change):
            if holder := {'HOLD': '유지', 'REVIEW': '재검토', 'REDUCE': '축소'}.get(row.get('holder')):
                lines.append(f'기존 보유 판단 · {holder} · 새 조건 적용 여부 확인')
        detailed_events[ticker] = events[:3]
        detail_events = [_event_line(event, cutoff, zone, zone_label) for event in detailed_events[ticker]]
        overlays[ticker] = '\n'.join([*lines, *detail_events, *([unsupported] if unsupported else [])])
        if actual_change:
            new_review_lines.append((0, f'{ticker} 공식 변경 · 기존 판단 적용 재검토'))
        elif not (result.review in {'CONFIRMED', 'CONFIRMED_CONDITIONAL'} or structure_change) and material_filing:
            status = primary_context_label(official_material) or '중요 유형 공시 접수 · 본문 확인 필요'
            new_review_lines.append((2, f'{ticker} {status}'))
    reviews = sorted(new_review_lines)
    market_lines.extend(line for _, line in reviews[:_OPENING_UPDATE_LIMIT])
    if len(reviews) > _OPENING_UPDATE_LIMIT:
        market_lines.append(f'그 외 공식 변경·중요 유형 공시 {len(reviews) - _OPENING_UPDATE_LIMIT}종목 · 장전 요약 참조')
    if news_coverage := _news_coverage_line(coverage):
        market_lines.append(news_coverage)
    incomplete = sum(r['status'] in {'UNAVAILABLE', 'PARTIAL', 'NOT_QUERIED', 'DISABLED', 'TIMEOUT', 'LOCK_BUSY'}
                     for r in coverage if r.get('topic') not in {'quotes', 'news'} and r.get('provider') != 'futures'
                     and r.get('reason') != 'ELIGIBLE_COMPLETED_NIGHT_UNAVAILABLE')
    if incomplete:
        market_lines.append(f'일부 추가 자료 미확인 ({incomplete}개 조회 범위)')
    actual_prices = observed_prices - synthetic_prices
    market_lines.append(f'장전 실제 가격 확인 {actual_prices}종목' if actual_prices else
                        '장전 주식 현재가 미확보' if completed_night else '장전 실제 가격 미확보')
    from app.services.preopen_collection_report import opening_quote_scope_note
    if quote_note := opening_quote_scope_note(coverage):
        market_lines.append(quote_note)
    if synthetic_prices:
        market_lines.append(f'장전 합성 시세 재생 {synthetic_prices}종목')
    if any(row['provider'] == 'futures' and row['status'] == 'UNAVAILABLE' for row in coverage):
        market_lines.append('장전 현재 선물 미확보')

    labels = opening_stock_labels(market, rows, roster)
    changes = _summary_changes(sources['events'], coverage, originals, detailed_events, cutoff, zone, zone_label, labels)
    summary = render_opening_summary(market, window, base, sources, generated_at,
        stocks=summary_stocks, labels=labels, changes=changes, base_status=_BASE_STATUS[base.status],
        supplemented=effective.metadata['rendered_completed'] if effective else 0)

    def message(message_id, sections):
        original = original_base.get(message_id)
        result = {'message_id': message_id, 'text': '\n\n'.join(sections)}
        if original:
            result['base_content_sha256'] = digest(original['text'])
        if message_id in supplements and message_id in originals:
            result['supplement_content_sha256'] = digest(originals[message_id]['text'])
        if effective and effective.metadata['rendered_completed'] and message_id == summary_id:
            result['effective_content_sha256'] = effective.metadata['effective_summary_sha256']
        return result

    messages = [message(market_id, [
        '\n'.join(market_lines), *([originals[market_id]['text']] if market_id in originals else []),
    ]), message(summary_id, [summary])]
    for original in details:
        ticker = original['message_id']
        if ticker in {market_id, summary_id}:
            continue
        sections = (['[장전 확인]\n' + overlays[ticker], original['text']]
                    if ticker in overlays else [original['text']])
        messages.append(message(ticker, sections))
    return messages
