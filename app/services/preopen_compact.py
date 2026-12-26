"""A versioned opening view of preserved decisions and newly checked conditions.

This renderer never edits the underlying accepted analysis. Facts and decisions
come from its structured rows; optional prose is an exact bounded-section quote
of the corresponding hash-bound accepted message, not a new model summary.
Soft size targets never truncate a material event or an accepted risk reason.
"""

from collections import defaultdict
from copy import deepcopy

from app.services.investor_display import AXIS_LABELS, DISPLAY_REVISION
from app.services.market_session import NEW_YORK, SEOUL
from app.services.new_buyer_base_contract import number
from app.services.preopen_applicability import assess_stock, confirmed_material_event, timely_material_filing
from app.services.preopen_market_summary import market_environment_lines
from app.services.preopen_retained_kis import SYNTHETIC
from app.services.preopen_summary import (
    OpeningSummaryStock, _conditions, _method_limitation, _omission, _prior_limitation_lines,
    opening_stock_labels, render_opening_summary,
)
from app.services.price_structure_v3_renderer_service import _price_display
from app.services.unified_snapshot_contract import digest


PRESENTATION = 'PREOPEN_COMPACT_V1'
_BASE_LABELS = {'REGULAR': '정기 분석', 'REGULAR_BACKFILL': '정기 보충 분석',
                'HISTORICAL_REGULAR': '이전 정기 분석',
                'HISTORICAL_REGULAR_BACKFILL': '이전 정기 보충 분석', 'NONE': '본 분석 미확보'}
_STATUS_LABELS = {'COMPLETE': '완료', 'PARTIAL': '일부 미완료', 'FAILED': '실패',
                  'MISSING': '결과 없음', 'IN_PROGRESS': '진행·종료 미확인',
                  'CORRUPT': '저장 결과 확인 실패'}
_COVERAGE_LABELS = {
    'NO_SIGNIFICANT_CHANGE': '확인 범위 내 중요 변경 미발견',
    'CONFIRMED_CHANGE': '공식 변경 확인', 'FILING_REVIEW': '공시 내용 확인 필요',
    'HEADLINE_REVIEW': '접수 자료 내용 확인 필요', 'PARTIAL': '일부 확인',
    'UNAVAILABLE': '확인 불가', 'NOT_QUERIED': '미조회', 'DISABLED': '조회 꺼짐',
    'TIMEOUT': '시간 초과', 'LOCK_BUSY': '공유 작업 실행 중',
}
_REASONS = {'HTTP_429': '호출 제한', 'RATE_LIMITED': '호출 제한으로 미조회',
            'QUERY_ROSTER_UNAVAILABLE': '조회 신원 미확보',
            'LOOKUP_ROSTER_EMPTY': '조회 명단 미확보',
            'IDENTITY_UNVERIFIED': '종목 신원 미확인', 'IDENTITY_UNAVAILABLE': '종목 신원 미확보',
            'IDENTITY_OR_SETTINGS_UNAVAILABLE': '종목 신원 또는 공급자 설정 미확보',
            'NETWORK_DISABLED': '신규 조회 비활성', 'DEADLINE': '수집 종료 시각 도달',
            'SHARED_LEASE_BUSY': '공유 작업 실행 중으로 신규 조회 보류',
            'SHARED_LEASE_UNAVAILABLE': '공유 작업 잠금 확인 불가로 신규 조회 보류',
            'COLLECTION_DEADLINE_REACHED': '수집 종료 시각 도달로 신규 조회 보류',
            'COLLECTOR_TIMEOUT': '수집 처리 시간 초과',
            'COLLECTOR_UNAVAILABLE': '수집 처리 중단'}
_COVERAGE_GAPS = {'NEWS_RESULTS_CAPPED': '검색 결과 상한 도달',
                  'PRIOR_WATERMARK_UNAVAILABLE': '이전 조회 기준 미확보',
                  'EVENT_NEWNESS_UNCONFIRMED': '신규 여부 미확정',
                  'FILING_PAGE_OR_METADATA_INCOMPLETE': '공시 목록·메타정보 일부 미확인',
                  'NEWS_NO_IN_WINDOW_RESULT_UNVERIFIED': '조회 기간 내 기사 확인 범위 미확정'}


def _display_rows(base, effective, roster, *, monitoring_roster_status=None):
    rows = tuple(effective.rows if effective else base.rows)
    if not roster and monitoring_roster_status is None:
        return rows, 'BASE_COHORT_ONLY'
    saved = {row['ticker']: row for row in rows}
    # Only the separately verified lookup roster supplies the current universe.
    # A prior result cannot silently add a formerly monitored stock.
    result, seen = [], set()
    for lookup in roster:
        ticker = lookup['ticker']
        if ticker in seen:
            raise ValueError('preopen_duplicate_lookup_subject')
        seen.add(ticker)
        row = None if lookup.get("awaiting_new_base") else saved.get(ticker)
        result.append(row if row is not None else dict(ticker=ticker, status='NO_BASE_ANALYSIS'))
    return tuple(result), monitoring_roster_status or 'VERIFIED_LOOKUP_ROSTER'


def _accepted_sections(row, detail, *, modern=False):
    """Return complete, literal paragraph fields only from a bound stock message."""
    if (not detail or detail.get('summary_row') != row
            or detail.get('content_sha256') != digest(detail.get('text', ''))):
        return {}
    text = detail['text']
    found = {}
    marker = '\n\n핵심 판단\n'
    if text.count(marker) == 1:
        paragraph, end, _ = text.partition(marker)[2].partition('\n\n')
        if paragraph.strip() and end:
            found['thesis'] = paragraph.strip()
    marker = '\n보유자: ' + str(row.get('holder')) + '\n'
    if text.count(marker) == 1:
        paragraph, end, _ = text.partition(marker)[2].partition('\n기준가격: ')
        if paragraph.strip() and end and '\n\n' not in paragraph:
            found['holder'] = paragraph.strip()
    if modern and 'holder' not in found:
        from app.services.investor_display import AXIS_LABELS, INVESTOR_DISPLAY_REVISIONS
        markers = ['\n기업 기준 보유 판단: ' + str(row.get('holder')) + '\n']
        if detail.get('display_revision') in INVESTOR_DISPLAY_REVISIONS:
            markers.append('\n' + AXIS_LABELS['holder'] + ': ' + str(row.get('holder')) + '\n')
        matches = [marker for marker in markers if text.count(marker) == 1]
        if len(matches) == 1:
            marker, = matches
            paragraph, end, _ = text.partition(marker)[2].partition('\n판단 균형:')
            if paragraph.strip() and end and '\n\n' not in paragraph:
                found['holder'] = paragraph.strip()
    return found


def _accepted_context(row, summary):
    """Read fields already bound by the saved/effective Summary consumer."""
    binding = (summary or {}).get('summary_binding') or {}
    if row not in binding.get('rows', ()):
        return {}
    context = ((binding.get('regular_context') or {}).get('stocks') or {}).get(row['ticker']) or {}
    return {name: item['text'] for name in ('economic_reason', 'holder_reason')
            if isinstance(item := context.get(name), dict)
            and isinstance(item.get('text'), str) and item['text'].strip()
            and item.get('path') and item.get('refs')}


def _risk_lines(row, accepted):
    projection = row.get('preopen') or {}
    business = (row.get('price_review') or {}).get('business') or {}
    lines = []
    if business.get('assessment') in {'CURRENT_MATERIAL', 'UNRESOLVED'}:
        reason = business.get('reason')
        lines.append('기존 사업 위험 · ' + (reason if isinstance(reason, str) and reason.strip()
                                         else '핵심 위험의 해소 여부 미확인 · 전체 본 분석 확인'))
    if projection.get('active_material_risk'):
        lines.append('기존 중요 위험 활성 · 해소 확인 전 기존 위험 조건 유지')
        if not lines[:-1] and not accepted.get('holder') and not accepted.get('thesis'):
            lines.append('위험 설명의 구조화 연결 미확인 · 전체 본 분석 원문 확인 필요')
    return lines


def _price_conditions(row, *, clarify_paths=False, merge_common=False):
    projection = row.get('preopen') or {}
    current = projection.get('current_scenario') or {}
    currency = projection.get('currency')
    lines = list(_conditions(row, clarify_paths=clarify_paths, merge_common=merge_common))
    target = number(current.get('target'))
    if currency and current.get('target_basis') and target is not None and target > 0:
        line = '기준가 시나리오 적격 저항 ' + _price_display(target, currency)
        if row.get('rr') and not any(item.startswith('기준본 당시 RR ') for item in lines):
            line += ' · 기준본 당시 RR ' + row['rr']
        lines.append(line)
    recent = projection.get('completed_observation') or {}
    if (recent.get('scope')=='OBSERVATION_ONLY' and recent.get('currency')==currency
            and recent.get('as_of')==projection.get('close_session') and recent.get('recent_low')):
        lines.append('정규 '+recent['as_of']+' 기준 일봉 저점 '+_price_display(recent['recent_low'],currency)
                     +(' · 이후 종가 하회 이력' if recent.get('close_lost') else '')
                     +' · 공식 무효화선과 별도')
    if row.get('invalidation') and not any(line.startswith('무효화 ') for line in lines):
        lines.append(row['invalidation'])
    return list(dict.fromkeys(lines))


def _coverage_lines(coverage, *, clarify_scope=False):
    lines = []
    for topic, label in (('filings', '공시'), ('news', '뉴스')):
        records = [record for record in coverage if record.get('topic') == topic]
        if not records:
            lines.append(label + ' · 조회·확인 범위 미확인')
            continue
        for record in records:
            status = record.get('status')
            text = _COVERAGE_LABELS.get(status, '확인 상태 미확인')
            if record.get('reason') in _REASONS:
                text += ' (' + _REASONS[record['reason']] + ')'
            gaps = ([_COVERAGE_GAPS[gap] for gap in record.get('coverage_gaps', ()) if gap in _COVERAGE_GAPS]
                    if clarify_scope else [])
            if gaps:
                text += ' (' + ' · '.join(dict.fromkeys(gaps)) + ')'
            provider = {'sec_edgar': 'SEC', 'opendart': 'DART', 'google_news_rss': 'Google News',
                        'naver_news': '네이버 뉴스'}.get(record.get('provider'), record.get('provider'))
            lines.append(label + ' · ' + text + (' · ' + provider if provider else ''))
    return list(dict.fromkeys(lines))


def _coverage_state(state, coverage, *, clarify_scope=False):
    """Describe each checked scope without changing applicability or its action."""
    prefix = '공시·뉴스 변경 범위 미확인'
    if not state.startswith(prefix + ' · '):
        return state
    return ' / '.join(_coverage_lines(coverage, clarify_scope=clarify_scope)) + state[len(prefix):]


def _base_reference(base, original):
    return dict(kind=getattr(base, 'selected_kind', 'REGULAR' if base.is_current else 'HISTORICAL_REGULAR'),
                session=base.session.isoformat() if base.session else None,
                generation_id=getattr(base, 'generation_id', None),
                source_generation_id=getattr(base, 'source_generation_id', None),
                content_sha256=digest(original['text']) if original else None)


def _detail_reference(row, detail, *, clarify_scope=False):
    if not clarify_scope:
        return '전체 기업·가격 분석은 위 기준본 원문 참조'
    has_detail = bool(isinstance(detail, dict) and isinstance(detail.get('text'), str)
                      and detail['text'].strip())
    if not has_detail:
        return '완료된 기업·가격 상세 문안 미확보 · 이번 장전 판단은 제한 상태'
    status = row.get('status')
    if status == 'COMPLETE':
        return '전체 기업·가격 분석은 위 기준본 원문 참조'
    if status == 'UNKNOWN_LIMIT':
        return '자료 제한을 명시한 기존 상세 원문 참조 · 완전한 기업·가격 판단은 미완료'
    if status == 'LEGACY':
        return '기존 상세 원문 참조 · 과거 형식의 구조화 판단은 미확보'
    return '기존 저장 문안 참조 · 완료된 기업·가격 판단은 미확보'


def _night_collection_lines(sources):
    proof = sources.get('night_futures') or {}
    if not proof:
        return []
    lines = []
    count = proof.get('physical_http')
    lines.append(f'야간선물 신규 HTTP 조회 {count}회' if type(count) is int and count >= 0
                 else '야간선물 신규 HTTP 조회 횟수 미확인')
    labels = {
        'KIS_MASTER_STALE_OR_POST_CUTOFF': '마스터 유효기간 또는 조회 마감 조건 미충족',
        'KIS_NIGHT_CONTRACT_UNAVAILABLE': '적격 계약 미확보',
        'KIS_NIGHT_CREDENTIALS_OR_CONTRACTS_UNAVAILABLE': '자격정보 또는 계약 미확보',
        'KIS_NIGHT_CREDENTIALS_UNAVAILABLE': '자격정보 미확보',
        'KIS_NIGHT_AUTH_UNAVAILABLE': '인증 결과 미확보',
        'NOT_DISPATCHED_DEADLINE': '마감 도달로 미조회',
        'NOT_DISPATCHED_PROVIDER_STOP': '공급자 중단 응답 이후 미조회',
        'NOT_DISPATCHED_APPROVAL_DENIED': '기존 실행 허용 범위에서 미조회',
        'NO_FROZEN_REQUEST': '이번 수집 계획에 조회 없음',
        'KIS_NIGHT_RECEIVED_AFTER_CUTOFF': '응답이 수집 마감 이후 도착',
        'HTTP_FAILURE': 'HTTP 응답 실패',
        'TRANSPORT_FAILURE': '전송 실패',
    }
    attempted = {row.get('slot'): row for row in proof.get('attempts', ()) if isinstance(row, dict)}
    groups = defaultdict(list)
    coverage = proof.get('coverage') or {}
    def order(slot):
        product, _, period = slot.partition(':')
        return ({'master': 0, 'auth': 1}.get(slot, 2), product,
                {'D': 0, 'W': 1, 'M': 2}.get(period, 3))
    for slot in sorted(coverage, key=order):
        reason = coverage[slot]
        if reason in {'CAPTURED', 'REUSED_ORIGINAL', 'AUTHENTICATED_MEMORY_ONLY',
                      'AUTHENTICATED_PRIVATE_CACHE', 'REUSED_VALID_TOKEN'}:
            continue
        subject = {'master': '마스터', 'auth': '인증 단계'}.get(slot, slot.replace('KOSPI200', '코스피200')
                  .replace('KOSDAQ150', '코스닥150').replace(':D', ' 일봉').replace(':W', ' 주봉').replace(':M', ' 월봉'))
        label = labels.get(reason, '응답·자료 기준 미충족 (' + str(reason) + ')')
        attempt = attempted.get(slot)
        if attempt and type(attempt.get('http_status')) is int:
            label += f" · HTTP {attempt['http_status']}"
        elif not attempt and reason not in {'REUSED_ORIGINAL', 'KIS_MASTER_STALE_OR_POST_CUTOFF'}:
            label += ' · 신규 요청 미전송'
        groups[label].append(subject)
    lines.extend('야간선물 · ' + '·'.join(subjects) + ' · ' + reason for reason, subjects in groups.items())
    return lines


def _collection_lines(sources, *, modern=False):
    """Describe captured calls and their absence without turning unknown into zero."""
    report = sources.get('collection_report') or {}
    execution = sources.get('execution_report') or {}
    lines = []
    count = report.get('captured_http_attempts')
    if report.get('prior_collector_outcome') == 'UNCONFIRMED' or report.get('http_count_status') == 'PRIOR_COLLECTOR_OUTCOME_UNKNOWN':
        lines.append('신규 금융 조회 결과 미확정 · 확보된 보존 자료로 표시')
    elif report.get('http_count_status') == 'CAPTURED' and type(count) is int and count >= 0:
        lines.append(f'이번 수집의 신규 금융 HTTP 조회 {count}회')
    elif report:
        lines.append('신규 금융 HTTP 조회 횟수 미확인')
    skip = execution.get('skip_reason')
    if skip in _REASONS:
        lines.append(_REASONS[skip])
    elif report.get('network_requested') is False:
        lines.append('신규 조회 미요청 · 보존 자료 사용')
    elif report.get('network_requested') and report.get('network_client_ready') is False:
        lines.append('금융 조회 연결 준비 미완료 · 공급자 응답 미확인')
    reasons = set(report.get('zero_http_reasons') or ())
    if 'LOOKUP_ROSTER_EMPTY' in reasons or any(row.get('reason') == 'LOOKUP_ROSTER_EMPTY'
                                              for row in sources['coverage']):
        lines.append('공시·뉴스 조회 명단 미확보로 미조회')
    if report.get('market_read_policy') == 'RETAINED_KR_MARKET_ONLY':
        lines.append('미국 장전 시장 자료·한국 야간선물은 보존 원문 사용 · 개별 공시·뉴스 확인 범위는 별도 표시')
    if modern:
        lines.extend(_night_collection_lines(sources))
    return lines


def render_compact_briefing(market, window, base, sources, generated_at, *, effective=None, roster=(),
                           presentation_version=PRESENTATION, display_revision=None, monitoring_roster_status=None):
    from app.services.preopen_briefing import (
        _event_line, _news_coverage_line, _price_line, _quote_from_capture, _stock_coverage,
        _summary_changes, _supplement_line,
    )

    zone, clock_name, country = (SEOUL, 'KST', '한국') if market == 'kr' else (NEW_YORK, 'ET', '미국')
    modern = presentation_version == 'PREOPEN_COMPACT_V3'
    if display_revision is not None and (display_revision != DISPLAY_REVISION or not modern):
        raise ValueError('preopen_display_revision')
    investor_clarity = display_revision == DISPLAY_REVISION
    clarify = presentation_version in {'PREOPEN_COMPACT_V2', 'PREOPEN_COMPACT_V3'}
    rows, universe = _display_rows(base, effective, roster, monitoring_roster_status=monitoring_roster_status)
    labels = opening_stock_labels(market, rows, roster)
    unbased = {r["ticker"] for r in roster if r.get("awaiting_new_base")}
    original_base = {message['message_id']: message for message in base.messages if message["message_id"] not in unbased}
    originals = {message['message_id']: message for message in (effective.messages if effective else base.messages)}
    supplements = effective.supplements if effective else {}
    market_id, summary_id = 'MARKET_' + market.upper(), 'SUMMARY_' + market.upper()
    cutoff = min(window.collection_end, generated_at)
    by_ticker = defaultdict(list)
    for record in sources['coverage']:
        if record.get('ticker'):
            by_ticker[record['ticker']].append(record)
    from app.services.preopen_regular_close import regular_close_references
    quotes = {row['ticker']: _quote_from_capture(sources, by_ticker[row['ticker']], row['ticker'])
              for row in rows}
    raw_refs = regular_close_references(base, window=window, rows=rows, quotes=quotes, cutoff=cutoff)
    summary_stocks, stock_sections, detailed_events = [], {}, {}
    report_openings, report_rows = {}, {}
    selected_status = getattr(base, 'selected_status', None) or (base.status if base.is_current else None)
    selected_kind = getattr(base, 'selected_kind', 'REGULAR' if base.is_current else 'HISTORICAL_REGULAR')
    selected_label = _BASE_LABELS.get(selected_kind, '저장 본 분석')
    if not base.is_current and base.session is not None:
        selected_label += ' · 이전 기준 참고'
    for ticker in unbased:
        originals.pop(ticker, None)
    for row in rows:
        ticker = row['ticker']
        events = sorted(sources['events'].get(ticker, ()), key=lambda event: (
            not confirmed_material_event(event, cutoff), not timely_material_filing(event, cutoff),
            not event.get('official'), not event.get('material'),
        ))
        # Retain every event here, including all official material candidates.
        # Telegram partitioning, not truncation, enforces its transport limit.
        detailed_events[ticker] = events
        quote = quotes[ticker]
        result = assess_stock(row, opening_session=window.opening_session, cutoff=cutoff, events=events,
                              coverage=_stock_coverage(by_ticker[ticker]), quote=quote,
                              prior_reference=not base.is_current, raw_reference=raw_refs.get(ticker))
        synthetic = bool(result.price.confirmed and quote and quote.get('evidence_class') == SYNTHETIC)
        price_line = _price_line(result.price, zone, clock_name) if result.price.confirmed else None
        if modern:
            observed = result.price
            report_openings[ticker] = dict(
                state=result.state, action=result.action, review=result.review,
                price_status=observed.status, confirmed=observed.confirmed,
                value=float(observed.value) if observed.value is not None else None,
                currency=observed.currency, source=observed.source,
                observed_at=observed.observed_at.isoformat() if observed.observed_at else None,
                close_change_pct=float(observed.close_change_pct) if observed.close_change_pct is not None else None,
                reference_rr=float(observed.reference_rr) if observed.reference_rr is not None else None,
                rr_label=observed.rr_label, price_line=price_line, synthetic_price=synthetic,
                base_is_current=base.is_current, base_session=base.session.isoformat() if base.session else None,
                opening_session=window.opening_session.isoformat(),
            )
            if observed.raw_close_reference is not None:
                report_openings[ticker]['comparison_reference'] = {
                    **observed.raw_close_reference.report(),
                    'comparison_as_of': observed.comparison_as_of.isoformat()}
            report_rows[ticker] = deepcopy(row)
        supplement = _supplement_line(supplements[ticker], base, zone, clock_name) if ticker in supplements else None
        accepted = _accepted_sections(row, originals.get(ticker), modern=modern)
        context = _accepted_context(row, originals.get(summary_id)) if modern and ticker not in unbased else {}
        holder_reason = context.get('holder_reason') or accepted.get('holder')
        summary_stocks.append(OpeningSummaryStock(row, result, price_line, synthetic, supplement,
                                                 holder_reason, context.get('economic_reason')))
        heading = [f'[{country} 장전 종목] {labels.get(ticker, ticker)} · {window.opening_session}',
                   f'기준본 {base.session or "미확보"} · {selected_label}']
        if ticker in unbased:
            heading.append('모니터링 등록·재개 또는 논지 변경 이후 첫 정규 분석 대기')
        if row.get('status') != 'COMPLETE':
            heading.append('본 분석 상태 · ' + _omission(row.get('status', 'NO_BASE_ANALYSIS'), modern=modern))
        else:
            axes = (('overall', AXIS_LABELS['overall']), ('economic', AXIS_LABELS['new_buyer']),
                    ('holder', AXIS_LABELS['holder'])) if investor_clarity else (
                        ('overall', '종합'), ('economic', '신규'), ('holder', '보유'))
            decisions = [label + ' ' + row[key] for key, label in axes if row.get(key)]
            heading.append('기존 판단 · ' + ' / '.join(decisions))
            projection = row.get('preopen') or {}
            price_basis = {'adjusted_close': '조정종가', 'unadjusted_close': '비조정종가',
                           'regular_close': '완료장 종가'}.get(projection.get('price_basis'), '가격 기준 미확인')
            if row.get('price'):
                heading.append(f'기준가격 {row["price"]} · {projection.get("close_session") or base.session} · {price_basis}')
        prior = []
        if accepted.get('thesis'):
            prior.append('기존 기업 논지 · ' + accepted['thesis'])
        if context.get('economic_reason'):
            prior.append('기존 경제 판단 근거 · ' + context['economic_reason'])
        if holder_reason:
            prior.append('기존 보유 논지 · ' + holder_reason)
        prior.extend(_risk_lines(row, accepted))
        if clarify:
            prior.extend(_prior_limitation_lines(row))
        if modern and (limitation := _method_limitation(row)):
            prior.append('독립 방법 제한 · ' + limitation)
        if row.get('action'):
            prior.append('기존 신규 조건 · ' + row['action'])
        if conditions := _price_conditions(row, clarify_paths=clarify, merge_common=modern):
            prior.append('기존 가격 조건 · ' + ' · '.join(conditions))
        update = ['장전 확인 · ' + _coverage_state(result.state, by_ticker[ticker], clarify_scope=clarify),
                  '오늘 · ' + result.action]
        update.append(price_line or '장전 현재가 미확인 · 기존 가격 조건 충족 여부 미확인')
        if supplement:
            update.append(supplement)
        event_lines = [_event_line(event, cutoff, zone, clock_name) for event in events]
        unsupported = sorted({form for record in by_ticker[ticker]
                              for form in record.get('unsupported_filing_forms', ())})
        if unsupported:
            event_lines.append('확인 범위 밖 SEC 공시 유형 · ' + ' / '.join(unsupported))
        stock_sections[ticker] = ['\n'.join(heading), *(['\n'.join(prior)] if prior else []),
                                  '\n'.join(update), *(['\n'.join(event_lines)] if event_lines else []),
                                  '\n'.join(_coverage_lines(by_ticker[ticker], clarify_scope=clarify)),
                                  _detail_reference(row, originals.get(ticker), clarify_scope=clarify)]

    expected_status = getattr(base, 'expected_cycle_status', base.status)
    header = [f'[{country} 장전 브리핑] 개장일 {window.opening_session} · '
              f'{generated_at.astimezone(zone):%H:%M} {clock_name}',
              f'직전 완료장 {window.base_session} 정기 회차 · {_STATUS_LABELS.get(expected_status, expected_status)}',
              f'선택 기준본 {base.session or "미확보"} · {selected_label}'
              + (' · ' + _STATUS_LABELS.get(selected_status, selected_status) if selected_status else '')]
    if base.cutoff:
        header.append(f'본 분석 자료 기준 {base.cutoff.astimezone(zone):%Y-%m-%d %H:%M} {clock_name}')
    header.append(f'종목 범위 {len(rows)}개 · ' + ({
        'CURRENT_OPERATING_ROSTER': '현재 활성 모니터링 명단',
        'OPERATING_ROSTER_UNAVAILABLE': '운영 명단 미확인 · 시장 관측만',
        'VERIFIED_LOOKUP_ROSTER': '검증된 종목 명단',
    }.get(universe, '기준본 명단 참고 · 현재 조회 명단 미확인')))
    report_opening_market = {} if modern else None
    market_lines = market_environment_lines(market, window, base, sources, compact=True, as_of=cutoff,
        modern=modern, report_capture=report_opening_market)
    actual_prices = sum(stock.applicability.price.confirmed and not stock.synthetic_price for stock in summary_stocks)
    checks = [f'장전 실제 가격 확인 {actual_prices}/{len(rows)}종목' if actual_prices else '장전 실제 주식 가격 미확보']
    checks.extend(_collection_lines(sources, modern=modern))
    if news := _news_coverage_line(sources['coverage'], clarify_scope=clarify):
        checks.append(news)
    else:
        checks.append('장전 뉴스 조회·확인 범위 미확인')
    incomplete = [record for record in sources['coverage'] if record.get('status') in {
        'UNAVAILABLE', 'PARTIAL', 'NOT_QUERIED', 'DISABLED', 'TIMEOUT', 'LOCK_BUSY'}]
    if incomplete:
        checks.append(f'미확인·부분 확인 자료 {len(incomplete)}개 범위 · 종목별 확인 상태 참조')
    changes = _summary_changes(sources['events'], sources['coverage'], originals, detailed_events,
                               cutoff, zone, clock_name, labels)
    summary = render_opening_summary(market, window, base, sources, generated_at, stocks=summary_stocks,
        labels=labels, changes=changes, base_status=_STATUS_LABELS.get(selected_status, '미확보'),
        supplemented=effective.metadata['rendered_completed'] if effective else 0,
        compact=True, clarify_scopes=clarify, modern=modern, preserve_avoid_reason=investor_clarity)

    def message(message_id, sections):
        original = original_base.get(message_id)
        output = dict(message_id=message_id, text='\n\n'.join(sections), presentation_version=presentation_version,
                      base_reference=_base_reference(base, original), universe_source=universe)
        if display_revision is not None:
            output['display_revision'] = display_revision
        if message_id in report_openings:
            output['report_opening'] = report_openings[message_id]
            output['report_row'] = report_rows[message_id]
        if modern and message_id == summary_id:
            output['report_opening_summary'] = {'changes': deepcopy(changes)}
        if message_id == market_id and report_opening_market is not None:
            output['report_opening_market'] = report_opening_market
        if original:
            output['base_content_sha256'] = digest(original['text'])
        if message_id in supplements and message_id in originals:
            output['supplement_content_sha256'] = digest(originals[message_id]['text'])
        if effective and effective.metadata['rendered_completed'] and message_id == summary_id:
            output['effective_content_sha256'] = effective.metadata['effective_summary_sha256']
        return output

    return [message(market_id, ['\n'.join(header), '\n'.join(market_lines) or '적격 시장 관측 미확보',
                                '\n'.join(checks)]), message(summary_id, [summary]),
            *(message(row['ticker'], stock_sections[row['ticker']]) for row in rows)]
