"""Explain how confirmed incremental evidence relates to frozen close decisions."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time
import re
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.services.market_session import exchange_session_open, preceding_exchange_session_date
from app.services.new_buyer_base_contract import number
from app.services.preopen_regular_close import RegularCloseReference


_OPENING_CLOCKS = {
    'kr': ('XKRX', ZoneInfo('Asia/Seoul'), time(8)),
    'us': ('XNYS', ZoneInfo('America/New_York'), time(4)),
}
_PRICE_BASES = {
    'adjusted_close': 'adjusted',
    'unadjusted_close': 'unadjusted',
    'regular_close': 'unadjusted',
}
_VALID_STRUCTURE = {'intact', 'wick_only_review'}
_PRICE_ONLY_WAIT = {
    'CURRENT_PRICE_RISK_REWARD_CONDITIONAL', 'CURRENT_PRICE_RISK_REWARD_POOR_CHASE',
}


@dataclass(frozen=True)
class PriceComparison:
    status: str
    value: Decimal | None = None
    currency: str | None = None
    observed_at: datetime | None = None
    source: str | None = None
    latency_seconds: Decimal | None = None
    close_change_pct: Decimal | None = None
    reference_rr: Decimal | None = None
    scenario: str | None = None
    rr_at_least_two: bool = False
    in_rr2: bool = False
    preference_relation: str = 'UNCONFIRMED'
    preference_conditional: bool = False
    raw_close_reference: RegularCloseReference | None = None
    comparison_as_of: datetime | None = None

    @property
    def confirmed(self) -> bool:
        return self.value is not None

    @property
    def rr_label(self) -> str | None:
        if self.reference_rr is None:
            return None
        display = f'{self.reference_rr:.2f}'
        if display == '2.00' and not self.rr_at_least_two:
            return '2배 미만'
        return f'{display}배'


@dataclass(frozen=True)
class Applicability:
    state: str
    action: str
    price: PriceComparison
    review: str = 'UNCONFIRMED'


def _instant(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None:
        return value.astimezone(UTC)
    return None


def _quote_observation(quote, opening_session, cutoff):
    observed = _instant(quote.get('observation_timestamp'))
    retrieved = _instant(quote.get('retrieved_at'))
    maximum_age = number(quote.get('max_age_seconds'))
    latency = number(quote.get('latency_seconds'))
    clock = _OPENING_CLOCKS.get(quote.get('market'))
    source = quote.get('source')
    value = number(quote.get('value'))
    if (observed is None or retrieved is None or cutoff is None or clock is None
            or not isinstance(source, str) or not source.strip()
            or quote.get('market_session') != 'pre_market' or not observed <= retrieved <= cutoff
            or maximum_age is None or maximum_age <= 0 or maximum_age > 60 or latency is None or latency < 0
            or max(latency, number((cutoff - observed).total_seconds())) > maximum_age
            or value is None or value <= 0):
        return None
    calendar, zone, earliest = clock
    local = observed.astimezone(zone)
    regular_open = exchange_session_open(calendar, opening_session)
    if (local.date() != opening_session or cutoff.astimezone(zone).date() != opening_session
            or local.time() < earliest or regular_open is None or cutoff >= regular_open
            or (quote.get('market') == 'kr' and local.time() >= time(8, 50))):
        return None
    latency = max(latency, number((retrieved - observed).total_seconds()))
    return value, observed, source, latency


def _preference(base, price):
    economics = base.get('economics') or {}
    boundary = number(economics.get('price'))
    if (not economics.get('candidate_id') or economics.get('side') not in {'LOW', 'HIGH'}
            or boundary is None or boundary <= 0
            or economics.get('price_basis') != base.get('price_basis')):
        return 'UNCONFIRMED', False
    relation = 'AT_OR_BELOW' if price <= boundary else 'ABOVE'
    return relation, economics.get('status') == 'CONDITIONAL'


def compare_price(summary_row, *, opening_session: date, cutoff: datetime, quote=None, raw_reference=None):
    """Compare one qualified observation with the accepted close/structure.

    The adapter supplies the observation and original capture times, adjustment
    basis, same-share-basis confirmation, latency and provider freshness limit.
    Query-time snapshots do not fulfill this interface.
    """
    if quote is None:
        return PriceComparison('UNAVAILABLE')
    base = summary_row.get('preopen') or {}
    observation = _quote_observation(quote, opening_session, _instant(cutoff))
    if observation is None:
        return PriceComparison('OBSERVATION_UNVERIFIED')
    adjustment = _PRICE_BASES.get(base.get('price_basis'))
    close = number(base.get('close'))
    if (not base.get('security_id') or quote.get('security_id') != base['security_id']
            or quote.get('market') != base['market'] or not base.get('currency')
            or quote.get('currency') != base['currency'] or quote.get('share_basis_comparable') is not True
            or quote.get('adjustment_basis') not in _PRICE_BASES.values()):
        return PriceComparison('BASIS_UNVERIFIED')

    price, observed, source, latency = observation
    values = dict(value=price, currency=base['currency'], observed_at=observed, source=source,
                  latency_seconds=latency)
    if (quote.get('observation_only') is True or quote.get('evidence_class') in {'SYNTHETIC_CONTRACT_FIXTURE', 'PROVIDER_RETAINED'}):
        return PriceComparison('OBSERVATION_ONLY', **values)
    if quote['adjustment_basis'] != adjustment or close is None or close <= 0:
        # Independent raw-close distance does not make any adjusted technical
        # level, RR, or economic boundary eligible. Even equal numeric closes
        # do not establish an adjustment conversion.
        if (isinstance(raw_reference, RegularCloseReference)
                and base.get('market') == 'us' and base.get('price_basis') == 'adjusted_close'
                and quote['adjustment_basis'] == 'unadjusted'
                and quote.get('evidence_class') == 'PROVIDER_LIVE'
                and raw_reference.ticker == summary_row.get('ticker')
                and raw_reference.security_id == base['security_id']
                and raw_reference.currency == base['currency']
                and raw_reference.session.isoformat() == base.get('close_session')
                and raw_reference.session == preceding_exchange_session_date('XNYS', opening_session)
                and raw_reference.value > 0):
            return PriceComparison('RAW_CLOSE_ONLY', **values,
                close_change_pct=(price - raw_reference.value) / raw_reference.value * 100,
                raw_close_reference=raw_reference, comparison_as_of=_instant(cutoff))
        return PriceComparison('OBSERVATION_ONLY', **values)

    preference, conditional = _preference(base, price)
    values.update(close_change_pct=(price - close) / close * 100,
                  preference_relation=preference, preference_conditional=conditional)
    current = base.get('current_scenario') or {}
    support = base.get('support') or {}
    band = base.get('support_scenario') or {}
    stop = number(current.get('stop')) if current.get('stop_ref') else None
    current_target = number(current.get('target')) if current.get('target_basis') else None
    band_target = number(band.get('target')) if band.get('target_basis') else None
    low, high = number(support.get('low')), number(support.get('high'))
    if stop is not None and 0 < stop and price <= stop:
        return PriceComparison('STOP_REACHED', **values)
    if summary_row.get('entry_quality') == 'BLOCKED' or current.get('status') in {
        'hard_invalid', 'accelerated_invalid',
    }:
        return PriceComparison('STRUCTURE_REVIEW', **values)
    if current_target is not None and price >= current_target:
        return PriceComparison('TARGET_REACHED', **values)
    if (current.get('status') not in _VALID_STRUCTURE or not support.get('candidate_id')
            or None in (stop, low, high) or not 0 < stop < low <= high):
        return PriceComparison('RR_UNVERIFIED', **values)

    target = scenario = None
    # The current target was determined at the old quote. Moving downward can
    # expose a closer barrier, so the original target needs an explicit bound.
    floor = number(current.get('applicable_from'))
    if (current_target is not None and floor is not None and floor <= price < current_target
            and current.get('possible_barrier') is None):
        target, scenario = current_target, 'CURRENT'
    elif (low <= price <= high and band_target is not None and high < band_target
          and band.get('assumption') is None):
        target, scenario = band_target, 'SUPPORT'
    if target is None:
        return PriceComparison('RR_UNVERIFIED', **values)

    upside, downside = target - price, price - stop
    rr_low, rr_high = number(band.get('rr2_low')), number(band.get('rr2_high'))
    in_rr2 = (band.get('intersection') == 'DISPLAYABLE' and rr_low is not None
              and rr_high is not None and low <= rr_low <= price <= rr_high <= high)
    return PriceComparison('RR_AVAILABLE', reference_rr=upside / downside, scenario=scenario,
                           rr_at_least_two=upside >= 2 * downside, in_rr2=in_rr2, **values)


_PRICE_STATES = {
    'UNAVAILABLE': '장전 가격 미확보',
    'OBSERVATION_UNVERIFIED': '장전 시세 관측 시각·지연 미확인',
    'BASIS_UNVERIFIED': '장전 시세의 동일 종목·가격 기준 비교 미확인',
    'OBSERVATION_ONLY': '장전 가격 관측 · 기준 종가 비교 보류',
    'RAW_CLOSE_ONLY': '장전 가격 관측 · 무조정 정규 종가 비교 · 조정 차트·RR 적용 미확인',
    'STOP_REACHED': '장전 가격이 기존 무효화선 이하',
    'STRUCTURE_REVIEW': '기존 지지 구조 재검토 상태',
    'TARGET_REACHED': '장전 가격이 기존 목표 저항 도달·상회',
    'RR_UNVERIFIED': '장전 가격 확인 · 기존 저항·무효화선 적용 미확인',
    'RR_AVAILABLE': '장전 가격 확인 · 기존 구조의 참고 손익비 비교',
}


def _avoid_entry(row, base):
    return (row.get('overall') == 'SELL' or row.get('economic') == 'AVOID'
            or bool(base.get('active_material_risk')))


def _entry_application(row, base, price):
    if _avoid_entry(row, base):
        return '기존 신규매수 회피·위험 조건 유지', 'NOT_APPLICABLE'
    if (row.get('entry_quality') == 'BLOCKED' or price.status == 'STRUCTURE_REVIEW'
            or price.status == 'STOP_REACHED'):
        return '완료봉 기준으로 기존 지지 구조 재검토', 'NOT_APPLICABLE'
    if price.status == 'TARGET_REACHED':
        return '기존 목표 저항 부근의 추격 진입 유의 · 구조 확인', 'NOT_APPLICABLE'
    if row.get('economic') != 'ATTRACTIVE':
        return '기존 기업·가격 판단의 확인 조건 대기', 'NOT_APPLICABLE'
    if base.get('technical_state') == 'ADVERSE':
        return '기존 기술 약화의 개선 신호 확인 대기', 'NOT_APPLICABLE'
    if base.get('confidence_veto'):
        return '기존 판단을 제한한 근거 확인', 'UNCONFIRMED'
    if price.raw_close_reference is not None:
        return '무조정 종가 차이 참고 · 개장 후 기존 가격·구조 조건 확인', 'UNCONFIRMED'
    if price.close_change_pct is None:
        return '개장 후 기존 가격·구조 조건 확인', 'UNCONFIRMED'
    if price.reference_rr is not None and not price.rr_at_least_two:
        return '기존 손익비 관찰 가격과 기술 조건 확인', 'NOT_APPLICABLE'
    if not price.rr_at_least_two or not price.in_rr2 or base.get('technical_state') not in {
        'SUPPORTIVE', 'MIXED', 'INSUFFICIENT',
    }:
        return '장전 가격과 기존 진입 조건의 적용 여부 확인', 'UNCONFIRMED'

    same_price = price.value == number(base.get('close'))
    if not same_price and price.preference_relation != 'AT_OR_BELOW':
        action = ('변경된 가격과 기존 경제적 선호 조건 재확인' if price.preference_relation == 'ABOVE'
                  else '변경된 가격의 경제적 조건 확인')
        return action, 'UNCONFIRMED'
    original_action = row.get('action_class')
    if original_action == 'REVIEW_NOW' and same_price:
        return '기존 신규매수 검토 조건 확인', 'CONFIRMED'
    if original_action in {'REVIEW_NOW', 'CONDITIONAL'} or (
        original_action == 'WAIT' and base.get('entry_reason') in _PRICE_ONLY_WAIT
        and base.get('technical_state') in {'SUPPORTIVE', 'MIXED'}
    ):
        return '기존 경제·기술 조건 유지 전제에서 조건부 검토', 'CONFIRMED_CONDITIONAL'
    return '기존 확인 조건의 충족 여부 점검', 'UNCONFIRMED'


def timely_material_filing(event, cutoff):
    """Identify a newly received filing of a potentially material type."""
    published = _instant(event.get('published_at'))
    deadline = _instant(cutoff)
    return (event.get('incremental') == 'CONFIRMED'
            and event.get('official') is True and event.get('material') is True
            and event.get('timestamp_uncertain') is not True and published is not None
            and deadline is not None and published <= deadline)


def confirmed_material_event(event, cutoff):
    """A filing category or item alone does not verify an economic change."""
    return (timely_material_filing(event, cutoff) and event.get('document_checked') is True
            and event.get('evidence_scope') == 'FILING_DOCUMENT')


def retained_primary_context(event):
    return (event.get('evidence_scope') == 'FILING_PRIMARY_CONTEXT' and event.get('document_checked') is True
            and (event.get('document_review') or {}).get('scope') == 'PRIMARY_ONLY')


def primary_context_label(event):
    if not retained_primary_context(event):
        return None
    if event['document_review'].get('observations'):
        return '공시 본문 일부 확인 · 영향 미평가'
    return '공시 본문 수신 · 표시 가능한 사업 문장 미확보 · 영향 미평가'


def _raw_comparison_caution(events):
    # Existing collection does not certify absence of corporate actions. A
    # specific possible share-unit change is reason to withhold even the raw
    # difference until reviewed; do not infer a split ratio from text.
    return any(re.search(r'\b(?:stock split|share split|reverse split|share consolidation|share subdivision|split ratio)\b|(?:액면|주식)\s*(?:분할|병합)',
                     str(event.get('title') or ''), flags=re.I)
        for event in events)


def assess_stock(summary_row, *, opening_session: date, cutoff: datetime, events=(),
                 coverage='UNKNOWN', quote=None, prior_reference=False, raw_reference=None):
    """Add an applicability explanation while leaving the accepted row untouched."""
    if summary_row.get('status') != 'COMPLETE':
        return Applicability('본 분석 미완료·제한', '분석 자료 확보 후 판단',
                             PriceComparison('UNAVAILABLE'))
    if prior_reference:
        return Applicability('이전 기준일 참고', '이번 개장일 적용 여부 확인 필요',
                             PriceComparison('UNAVAILABLE'))

    price = compare_price(summary_row, opening_session=opening_session, cutoff=cutoff, quote=quote,
        raw_reference=raw_reference if raw_reference is not None and not _raw_comparison_caution(events) else None)
    price_state = _PRICE_STATES[price.status]
    base = summary_row.get('preopen') or {}
    official_reviews = [event for event in events if timely_material_filing(event, cutoff)]
    if official_reviews:
        if any(confirmed_material_event(event, cutoff) for event in official_reviews):
            state, action = '중요 공식 변경 확인', '새 공식 근거로 기존 판단의 적용 여부 재평가'
        elif label := next((label for event in official_reviews if (label := primary_context_label(event))), None):
            state, action = label, '공시 내용의 영향을 확인한 뒤 기존 판단의 적용 여부 검토'
        else:
            state, action = '중요 유형 공시 접수 · 본문 확인 필요', '공시 본문을 확인한 뒤 기존 판단의 적용 여부 재평가'
        if _avoid_entry(summary_row, base):
            action = '기존 신규매수 회피·위험 조건 유지 · ' + action
        return Applicability(f'{state} · {price_state}', action, price)

    action, review = _entry_application(summary_row, base, price)
    if events or coverage != 'CHECKED':
        coverage_state = '신규 자료 내용·시점 확인 필요' if events else '공시·뉴스 변경 범위 미확인'
        if review in {'CONFIRMED', 'CONFIRMED_CONDITIONAL'}:
            action, review = '신규 자료와 기존 가격·구조 조건 확인', 'UNCONFIRMED'
    else:
        coverage_state = '확인 범위 내 중요 변경 미발견'
    return Applicability(f'{coverage_state} · {price_state}', action, price, review)
