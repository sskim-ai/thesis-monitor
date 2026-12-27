"""Static investor report rendering from an accepted presentation document.

No model, quote, indicator, valuation, or investment-decision calculation belongs
here. Numeric transformations below are restricted to formatting and CSS/SVG
coordinates. Original message text is escaped and retained verbatim in the
appendix. Assets are embedded so the result is readable without a network.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from html import escape
from pathlib import Path
import re
from typing import Any
from zoneinfo import ZoneInfo

from app.services.investor_report_brief import (
    market_index_rows, opening_night_rows, us_opening_futures, sector_presentation,
    _label as _market_label,
)


_ASSETS = Path(__file__).with_name("report_assets")
_MISSING = "미확보"
_AXIS_LABELS = {
    "overall": "기업 방향",
    "valuation": "현재 가치 부담",
    "new_buyer": "경제적 신규 매력",
    "entry": "현재 진입 행동",
    "holder": "기업 기준 보유 판단",
}
_ENTRY_LABELS = {
    "WAIT": "진입 대기", "AVOID": "신규 회피", "REVIEW": "신규 검토",
    "REVIEW_NOW": "신규 검토",
    "CONDITIONAL": "조건부 진입", "CONDITIONAL_ENTRY": "조건부 진입",
    "ENTRY_REVIEW": "신규 검토", "INCOMPLETE": "분석 제한",
}
_REGIME_LABELS = {
    "BROAD_RISK_OFF": "시장 전반 위험 회피",
    "BROAD_RISK_ON": "시장 전반 위험 선호",
    "NARROW_LEADERSHIP": "일부 업종 주도",
    "MIXED": "방향 혼재", "UNRESOLVED": "판단 유보",
    "DATA_INSUFFICIENT": "판단 자료 부족",
}
_REASON_LABELS = {
    "business": "사업·실적", "profit_engine": "이익 동력",
    "earnings_quality": "이익의 질", "economic_check": "이익·현금 점검",
    "economic_reason": "경제적 신규 판단 근거", "valuation": "기업가치 판단",
    "economic": "경제적 판단", "new_buyer": "신규 판단 근거",
    "holder": "보유 판단 근거", "holder_reason": "보유 판단 근거",
    "technical": "기술 구조", "price": "가격 조건", "entry": "진입 조건",
    "caution": "경제 환경·제약", "leadership": "주도 업종",
    "breadth": "시장 참여", "barrier_sensitivity": "중간 장벽·손익비",
    "main": "핵심 판단", "core": "핵심 판단", "rationale": "판단 근거",
    "overall_reason": "기업 방향 근거", "technical_reason": "기술 구조 근거",
    "holder_risk": "보유 위험", "material_risks": "주요 위험",
    "judgment_price_scope": "경제 판단 가격 기준", "price_basis_lines": "가격 기준 제한",
    "valuation_lines": "가치평가 배수 기준",
    "breadth_state": "시장 참여", "flows_or_participation": "수급·시장 참여",
    "rates_or_macro_context": "금리·경제 환경",
}
_UNITS = {
    "pct": "%", "percent": "%", "percent_points": "%p", "bp": "bp",
    "index": "", "points": "pt", "point": "pt", "KRW": "원",
    "USD": "USD", "usd": "USD", "USD_per_barrel": "USD/배럴", "usd_per_barrel": "USD/배럴",
    "usd/share": "USD/주", "usd/shares": "USD/주", "ratio": "배", "multiple": "배", None: "",
    "KRW/share": "원/주", "USD/share": "USD/주",
    "KRW/shares": "원/주", "USD/shares": "USD/주",
}
_BASIS_LABELS = {
    "adjusted_close": "조정종가", "unadjusted_close": "비조정 종가",
    "ATOMIC_PROVIDER_SNAPSHOT": "공급자 스냅샷",
    "CFS": "연결", "OFS": "별도", "consolidated": "연결",
    "separate": "별도", "CONSOLIDATED": "연결", "SEPARATE": "별도",
    "sec_companyfacts_entity_wide": "SEC 기업 전체 공시",
    "KRW_CLOSE_DIVIDED_BY_KRW_PER_SHARE_FY1_EPS": "종가 ÷ FY1 주당이익",
    "provider_native_latest_snapshot": "공급자 최신 스냅샷",
}
_PARTICIPANT_LABELS = {"foreign": "외국인", "retail": "개인", "institution": "기관", "individual": "개인"}
_QUALITY_NOTES = {"unusually_high_or_low_operating_margin": "영업이익률 수준의 원인 확인 필요"}
_PROVIDER_LABELS = {
    "kiwoom_rest": "키움", "kiwoom": "키움", "ohlcv_analyst": "OHLCV Analyst",
    "opendart": "DART", "sec_edgar": "SEC", "ecos": "한국은행", "fred": "FRED",
    "kis": "KIS", "finnhub": "Finnhub",
}


def _e(value: Any) -> str:
    return escape("" if value is None else str(value), quote=True)


def _mapping(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _rows(value: Any) -> list[dict]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
        return number if number.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _number(value: Any, digits: int | None = None, *, signed: bool = False) -> str:
    number = _decimal(value)
    if number is None:
        return _MISSING
    if digits is None:
        result = format(number, ",f")
        if "." in result:
            result = result.rstrip("0").rstrip(".")
    else:
        result = format(number, f",.{digits}f")
    # Do not show a negative zero introduced only by rounding for display.
    if number == 0 or (digits is not None and Decimal(format(number, f".{digits}f")) == 0):
        result = result.lstrip("-")
    if signed and not result.startswith("-"):
        result = "+" + result
    return result


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("text", "display", "label", "reason", "rationale"):
            if isinstance(value.get(key), str):
                return value[key]
    return ""


def _texts(value: Any) -> list[str]:
    if isinstance(value, list):
        return [text for row in value if (text := _text(row))]
    text = _text(value)
    return [text] if text else []


def _unit(value: Any) -> str:
    return _UNITS.get(value, str(value or ""))


def _basis(value: str) -> str:
    if value in _BASIS_LABELS:
        return _BASIS_LABELS[value]
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*_[A-Za-z0-9_]+", value):
        return "상세 기준은 원문 참조"
    return value


def _display(observation: dict, *, digits: int | None = None) -> str:
    for key in ("display", "display_value", "value_text"):
        if isinstance(observation.get(key), str) and observation[key]:
            return re.sub(r"(?<![A-Za-z])usd(?![A-Za-z])", "USD", observation[key], flags=re.IGNORECASE)
    value = observation.get("value")
    if _decimal(observation.get("display_value")) is not None:
        value = observation["display_value"]
        observation = {**observation, "unit": observation.get("display_unit", observation.get("unit"))}
    if value is None:
        return _MISSING
    number = _number(value, digits)
    if number == _MISSING:
        return _MISSING
    unit = _unit(observation.get("unit"))
    return number + (" " + unit if unit else "")


def _tone(value: Any) -> str:
    number = _decimal(value)
    return "rise" if number is not None and number > 0 else "fall" if number is not None and number < 0 else "flat"


def _delta(observation: dict) -> str:
    for key, unit in (("change_bp", "bp"), ("change_pct", "%")):
        if _decimal(observation.get(key)) is not None:
            value = observation[key]
            return f'<strong class="delta {_tone(value)}">{_e(_number(value, 2, signed=True))}{unit}</strong>'
    text = observation.get("change_note") or "비교 자료 미확보"
    return f'<span class="v2-mini-note">{_e(text)}</span>'


def _observed(observation: dict) -> str:
    return _text(observation.get("observed_date")) or _text(observation.get("date"))


def _source_note(value: dict, *, include_ref: bool = False, include_note: bool = True) -> str:
    parts = []
    if value.get("provider"):
        provider = str(value["provider"])
        parts.append(_PROVIDER_LABELS.get(provider, provider))
    if _observed(value):
        parts.append("관측 " + _observed(value))
    if value.get("previous_observed_date"):
        parts.append("비교 " + str(value["previous_observed_date"]))
    scope = {"REGULAR_BASE_OBSERVATION": "정규 보존 관측", "OPENING_SELECTED_OBSERVATION": "장전 확인 관측"}.get(value.get("scope"))
    if scope:
        parts.append(scope)
    for key in (("price_basis", "basis", "note") if include_note else ("price_basis", "basis")):
        if _text(value.get(key)):
            text = _text(value[key])
            parts.append(_QUALITY_NOTES.get(text, text) if key == "note" else _basis(text))
    rendered = f'<div class="v2-mini-note">{_e(" · ".join(parts))}</div>' if parts else ""
    if include_ref:
        refs = value.get("source_ref") or value.get("evidence_ref") or value.get("refs")
        if refs:
            refs_text = " · ".join(map(str, refs)) if isinstance(refs, list) else str(refs)
            rendered += f'<details class="report-ref"><summary>근거 위치</summary><div>{_e(refs_text)}</div></details>'
    return rendered


def _empty(text: str) -> str:
    return f'<div class="report-empty">{_e(text)}</div>'


def _kpi(row: dict, *, observation_timestamp: bool = False) -> str:
    label = _market_label(row) or "관측값"
    universe = _text(row.get("universe"))
    if universe and not str(label).startswith(universe):
        label = f'{universe} · {label}'
    change_only = _decimal(row.get("value")) is None and any(_decimal(row.get(key)) is not None for key in ("change_pct", "change_bp"))
    if change_only:
        key, unit = ("change_bp", "bp") if _decimal(row.get("change_bp")) is not None else ("change_pct", "%")
        main = f'<b class="{_tone(row[key])}">{_e(_number(row[key], 2, signed=True))}{unit}</b><span class="v2-mini-note">변화폭</span>'
    else:
        value = _decimal(row.get("value"))
        # Market price/index display is two decimals, matching the existing
        # rendered briefing. Preserve a reported third decimal for rate levels.
        digits = 3 if row.get("unit") in {"pct", "percent"} and value is not None and value.as_tuple().exponent < -2 else 2
        main = f'<b>{_e(_display(row, digits=digits))}</b>{_delta(row)}'
    return (
        f'<div class="v2-kpi"><span class="v2-label">{_e(label)}</span>'
        f'{main}{_source_note(row, include_note=False)}'
        + (f'<div class="report-time">관측 {_e(row.get("observation_timestamp"))}</div>' if observation_timestamp and row.get("observation_timestamp") else "") + '</div>'
    )


def _auxiliary(rows: list[dict], *, market: str) -> str:
    if not rows:
        return ""
    # Keep the existing owner-selected order; this is not a ranking or a new
    # market taxonomy. Additional metrics remain accessible in native details.
    visible_count = min(3, len(rows))
    css = 'three' if visible_count == 3 else 'two'
    output = [f'<div class="v2-grid report-aux {css}">', ''.join(_kpi(row) for row in rows[:visible_count]), '</div>']
    if len(rows) > visible_count:
        output.extend((
            '<details class="report-aux-more"><summary>시장 보조지표 더보기 · ', str(len(rows)-visible_count), '개</summary>',
            '<div class="v2-grid report-aux two">', ''.join(_kpi(row) for row in rows[visible_count:]), '</div></details>',
        ))
    return ''.join(output)


def _sector_panels(sectors: list[dict]) -> str:
    changes = [_decimal(row.get("change_pct")) for group in sectors for side in ("top", "bottom") for row in _rows(group.get(side))]
    maximum = max((abs(v) for v in changes if v is not None), default=Decimal(1)) or Decimal(1)
    panels = []
    for group in sectors:
        sides = []
        for side, label in (("top", "상대 강세 TOP3"), ("bottom", "상대 약세 BOTTOM3")):
            items = []
            for row in _rows(group.get(side))[:3]:
                change = _decimal(row.get("change_pct"))
                width = min(abs(change) / maximum * 50, Decimal(50)) if change is not None else Decimal(0)
                left = Decimal(50) - width if change is not None and change < 0 else Decimal(50)
                items.append(
                    '<div class="v2-barline"><div class="v2-barlabel">'
                    f'<span>{_e(row.get("label") or row.get("series"))}</span>'
                    + (f'<strong class="delta {_tone(change)}">{_e(row["quoted_pct"])}</strong>' if row.get("quoted_pct") else _delta(row)) + '</div>'
                    f'<div class="v2-track" aria-hidden="true"><i class="{_tone(change)}" '
                    f'style="--w:{width:.5f}%;--x:{left:.5f}%"></i></div></div>'
                )
            sides.append(f'<div><div class="v2-rank">{label}</div>{"".join(items) or _empty("자료 미확보")}</div>')
        panels.append(
            f'<section class="v2-panel sector-panel"><h3>{_e(group.get("universe") or group.get("label"))}</h3>'
            f'<div class="sector-pair">{"".join(sides)}</div>{_source_note(group)}'
            + ('<div class="v2-mini-note">기준 정규 원문 인용 · 구조화 순위 미포함</div>'
               + _disclosure("인용 원문", "\n".join(group.get("quoted_lines") or [])) if group.get("retained_quote") else "") + '</section>'
        )
    return '<div class="v2-grid sector-grid">' + "".join(panels) + '</div>'


def _flows(rows: list[dict]) -> str:
    if not rows:
        return _empty("실제 투자자별 수급 미확보")
    universes = list(dict.fromkeys(str(row.get("universe") or "시장") for row in rows))
    participants = list(dict.fromkeys(str(row.get("participant") or "수급") for row in rows))
    header = '<thead><tr><th scope="col">시장</th>' + ''.join(f'<th scope="col">{_e(_PARTICIPANT_LABELS.get(p,p))}</th>' for p in participants) + '</tr></thead>'
    body = []
    for universe in universes:
        cells = [f'<th scope="row">{_e(universe)}</th>']
        for participant in participants:
            matches = [r for r in rows if str(r.get("universe") or "시장") == universe and str(r.get("participant") or "수급") == participant]
            row = matches[0] if matches else {}
            display = _display(row)
            cells.append(f'<td class="{_tone(row.get("value"))}">{_e(display)}</td>')
        body.append('<tr>' + ''.join(cells) + '</tr>')
    dates = list(dict.fromkeys(_observed(row) for row in rows if _observed(row)))
    scopes = list(dict.fromkeys(_text(row.get("scope")) for row in rows if _text(row.get("scope"))))
    if any(row.get("exchange_basis") == "KRX_NXT_INTEGRATED" for row in rows):
        scopes.append("KRX·NXT 통합")
    context = " · ".join(dates + scopes)
    return f'<div class="report-flow-wrap"><table class="v2-flow">{header}<tbody>{"".join(body)}</tbody></table></div><div class="v2-mini-note">{_e(context)}</div>'


def _retained_flow_table(lines: list[str], expected_date: str) -> str:
    """Render known retained KRX/NXT lines as a quoted table, not facts."""
    rows = {}
    pattern = (r'(KOSPI|KOSDAQ) 순매수 \(KRX·NXT 통합, (\d{4}-\d{2}-\d{2})\) · '
               r'외국인 ([+-][0-9,]+\.[0-9]{2})억원 / 기관 ([+-][0-9,]+\.[0-9]{2})억원 / 개인 ([+-][0-9,]+\.[0-9]{2})억원')
    for line in lines:
        match = re.fullmatch(pattern, line)
        if not match or match[2] != expected_date or match[1] in rows:
            return _disclosure('기준 정규 수급 원문 · 구조화 자료 미포함', '\n'.join(lines))
        cells = match.groups()[2:]
        if any(_decimal(value.replace(',', '')) is None for value in cells):
            return _disclosure('기준 정규 수급 원문 · 구조화 자료 미포함', '\n'.join(lines))
        rows[match[1]] = cells
    if not rows:
        return _empty('실제 투자자별 수급 미확보')
    body = []
    for market in ('KOSPI', 'KOSDAQ'):
        if market in rows:
            body.append('<tr><th scope="row">'+market+'</th>'+''.join(
                f'<td class="{_tone(value.replace(",", ""))}">{_e(value)}</td>' for value in rows[market])+'</tr>')
    return ('<div class="report-flow-wrap"><table class="v2-flow"><thead><tr><th scope="col">억원</th>'
            '<th scope="col">외국인</th><th scope="col">기관</th><th scope="col">개인</th></tr></thead><tbody>'
            + ''.join(body) + '</tbody></table></div><div class="v2-mini-note">기준 정규 원문 인용 · KRX·NXT 통합 · '
            + _e(expected_date) + ' · 구조화 수급 미포함</div>' + _disclosure('인용 원문', '\n'.join(lines)))


def _breadth(rows: list[dict]) -> str:
    if not rows:
        return _empty("거래소 전체 등락 종목 집계 미확보")
    output = []
    for row in rows:
        values = [(key, _decimal(row.get(key)) or Decimal(0), label, css) for key, label, css in (("up", "상승", "rise"), ("flat", "보합", "flat"), ("down", "하락", "fall"))]
        total = sum(value for _, value, _, _ in values)
        bars = ''.join(f'<i class="{css}" style="width:{value/total*100 if total else Decimal(0):.5f}%"></i>' for _, value, _, css in values if value >= 0)
        labels = ' · '.join(f'{label} {_number(row.get(key))}' for key, _, label, _ in values)
        scope = _text(row.get("scope")) or _text(row.get("coverage")) or "관측 집계 대상"
        output.append(
            f'<div class="v2-breadth"><b>{_e(row.get("universe") or row.get("label"))}</b>'
            f'<div class="v2-stack" aria-hidden="true">{bars}</div>'
            f'<div class="v2-breadth-label"><span>{_e(labels)}</span></div>'
            f'<div class="v2-mini-note">{_e(scope)}{(" · " + _e(_observed(row))) if _observed(row) else ""}</div></div>'
        )
    return ''.join(output)


def _night_futures(rows: list[dict]) -> str:
    if not rows:
        return _empty("국내 야간선물 자료 미확보")
    output = []
    for row in rows:
        start = _text(row.get("session_start_at"))
        end = _text(row.get("session_end_at"))
        session = f'{start} → {end}' if start or end else _observed(row)
        if start and end:
            try:
                start_at = datetime.fromisoformat(start.replace("Z", "+00:00"))
                end_at = datetime.fromisoformat(end.replace("Z", "+00:00"))
                if start_at.tzinfo and end_at.tzinfo:
                    start_at, end_at = (dt.astimezone(ZoneInfo("Asia/Seoul")) for dt in (start_at, end_at))
                    session = f'{start_at:%m/%d %H:%M}–{end_at:%m/%d %H:%M} KST'
            except ValueError:
                pass
        reason = row.get("comparison_reason")
        basis = "동일 계약 직전 야간 종가 대비" if reason == "SAME_CONTRACT_PREVIOUS_NIGHT_CLOSE_VERIFIED" else (_text(row.get("comparison_note")) or "비교 기준 미확보")
        maturity = row.get("contract_maturity")
        output.append(
            f'<div class="v2-panel"><div class="v2-statrow"><div><b>{_e(row.get("label") or row.get("series"))}</b>'
            f'<small>{_e("계약 " + str(maturity)) if maturity else ""}</small></div>'
            f'<div class="v2-statvalue"><b>{_e(_display(row))}</b>{_delta(row)}</div></div>'
            f'<div class="report-time">{_e(session)}</div><div class="v2-mini-note">{_e(basis)}</div>'
            f'{_source_note(row, include_note=False)}</div>'
        )
    return '<div class="v2-grid two">' + ''.join(output) + '</div>'


def _market_section(document: dict) -> str:
    market = _mapping(document.get("market_data"))
    regime = market.get("regime")
    if isinstance(regime, dict):
        regime_value = regime.get("label") or regime.get("value") or regime.get("state")
        confidence = regime.get("confidence")
    else:
        regime_value, confidence = regime, market.get("confidence")
    regime_label = market.get("regime_label") or _REGIME_LABELS.get(regime_value, regime_value) or "시장 판단 자료 미확보"
    regime_label = _REGIME_LABELS.get(regime_label, regime_label)
    confidence = {"HIGH": "확신도 높음", "MEDIUM": "확신도 보통", "LOW": "확신도 낮음"}.get(confidence, confidence)
    kind = document.get('kind')
    country = document.get('market')
    opening = kind == 'preopen'
    from app.services.preopen_collection_report import opening_reference_only
    reference_only = opening_reference_only(document)
    sectors, unmatched_sectors, _ = sector_presentation(market, country) if kind != 'research' else (_rows(market.get('sectors')), [], False)
    fx = _rows(market.get('fx'))
    output = [
        '<section id="brief"><h2>01 · 시장 브리핑</h2>',
        '<div class="v2-regime"><div><span class="v2-label">' + ('기준 정규 시장 환경' if opening else '시장 환경') + '</span>',
        f'<b>{_e(regime_label)}</b></div><span class="v2-confidence">{_e(confidence)}</span></div>',
    ]
    def index_cards(which, title):
        rows = market_index_rows(market, which)
        return '<div class="v2-section-title">'+_e(title)+'</div>' + (('<div class="v2-grid indexes">'+''.join(_kpi(row) for row in rows)+'</div>') if rows else _empty('주요 지수 자료 미확보'))
    if opening and country == 'kr':
        output.append(index_cards('us','미국 완료장 ETF'))
        output.append('<div class="v2-section-title">국내 야간선물 <small>선택된 완료 야간 세션</small></div>')
        output.append(_night_futures(opening_night_rows(document)))
        output.append(index_cards('kr','한국 보존 지수' if reference_only else '한국 직전 완료장'))
    elif opening and country == 'us':
        output.append('<div class="v2-section-title">미국 장전 선물 <small>적격 계약·관측 시점</small></div>')
        rows = us_opening_futures(document)
        output.append('<div class="v2-grid two">'+''.join(_kpi(row, observation_timestamp=True) for row in rows)+'</div>' if rows else _empty('적격 미국 장전 선물 미확보'))
        output.append(index_cards('us','미국 보존 ETF' if reference_only else '미국 직전 완료장 ETF'))
    else:
        rows = market_index_rows(market, country) or _rows(market.get('indices'))
        output.append('<div class="v2-grid indexes">'+''.join(_kpi(row) for row in rows)+'</div>' if rows else _empty('주요 지수 자료 미확보'))
    primary = market_index_rows(market, 'kr') + market_index_rows(market, 'us')
    relative = [r for r in (_rows(market.get('auxiliary')) or _rows(market.get('relative')) or _rows(market.get('style'))) if r not in primary]
    if relative:
        output.append(_auxiliary(relative, market=str(country or '')))
    output.append('<div class="v2-section-title">업종 등락 <small>상대 순위 · 0% 중심 공통 축'+(' · 기준 정규' if opening else '')+'</small></div>')
    if sectors:
        output.append(_sector_panels(sectors))
    else:
        output.append(_empty('업종 순위 자료 미확보'))
    if unmatched_sectors:
        output.append(_disclosure('시각화 미지원 · 보존 업종 원문', '\n'.join(unmatched_sectors)))
    if country == 'kr':
        flow = _rows(market.get('flows'))
        flow_html = _flows(flow) if flow or not market.get('retained_flow_lines') else _retained_flow_table(_texts(market['retained_flow_lines']), str(market.get('base_completed') or document.get('completed') or ''))
        output.append('<div class="v2-grid two"><div class="v2-panel"><h3>투자자별 수급</h3>'+flow_html+'</div><div class="v2-panel"><h3>시장 참여</h3>'+_breadth(_rows(market.get('breadth')))+'</div></div>')
    else:
        output.append('<div class="v2-panel"><h3>시장 참여</h3>'+_breadth(_rows(market.get('breadth')))+'</div>')
        if opening:
            output.append(index_cards('kr','한국 완료장 참고'))
    output.append('<div class="v2-section-title">환율 <small>각 지표의 관측일 기준</small></div>')
    output.append('<div class="v2-grid macro-grid">'+''.join(_kpi(row) for row in fx if row.get('series')!='DTWEXBGS')+'</div>' if fx else _empty('환율 자료 미확보'))
    market_notes = _texts(market.get("notes"))
    if document.get('kind') == 'preopen':
        from app.services.preopen_collection_report import opening_quote_report_line
        if quote_note := opening_quote_report_line(
            document.get('opening_coverage') or [], (stock.get('ticker') for stock in _rows(document.get('stocks')))):
            market_notes.append(quote_note)
    if document.get("kind") == "preopen" and market.get("opening_capture_status") == "METADATA_NOT_INCLUDED":
        output.append('<div class="report-limit">장전 수치 구조화 자료 미포함 · 장전 원문 참조</div>')
    unavailable = _rows(market.get("unavailable"))
    for row in unavailable:
        text = _text(row.get("text"))
        if text:
            market_notes.append(" · ".join(part for part in (_text(row.get("label")), text) if part))
    if market_notes:
        output.append(_disclosure("시장 자료 범위", "\n".join(market_notes), css="report-market-evidence"))
    output.append('</section>')
    return ''.join(output)


def _anchor(ticker: Any) -> str:
    value = str(ticker or "unknown")
    safe = value if re.fullmatch(r"[A-Za-z0-9_-]+", value) else sha256(value.encode("utf-8")).hexdigest()[:16]
    return 'stock-' + safe


def _axis(stock: dict, axis: str) -> str:
    value = _mapping(stock.get("axes")).get(axis)
    if isinstance(value, dict):
        value = value.get("value") or value.get("status") or value.get("state")
    return str(value) if value is not None else _MISSING


def _pill(value: Any, *, axis: str | None = None) -> str:
    value = str(value) if value is not None else _MISSING
    if axis == "entry":
        display = _ENTRY_LABELS.get(value, value)
        css = "pos" if value in {"REVIEW", "REVIEW_NOW", "CONDITIONAL", "CONDITIONAL_ENTRY", "ENTRY_REVIEW"} else "neg" if value == "AVOID" else "neutral"
    elif axis == "holder":
        display = value
        css = "neg" if value in {"REVIEW", "REDUCE", "SELL"} else "neutral"
    else:
        display = value
        css = "pos" if value in {"BUY", "SUPPORTIVE", "ATTRACTIVE"} else "neg" if value in {"SELL", "BURDEN", "BURDENSOME", "AVOID"} else "neutral"
    return f'<span class="pill {css}">{_e(display)}</span>'


def _stock_name(stock: dict) -> str:
    return str(stock.get("name") or stock.get("ticker") or "종목명 미확보")


def _stock_links(stocks: list[dict], *, empty: str = "없음") -> str:
    if not stocks:
        return f'<span class="small">{_e(empty)}</span>'
    return ''.join(f'<a data-stock-link href="#{_e(_anchor(row.get("ticker")))}">{_e(_stock_name(row))}</a>' for row in stocks)


def _decision_section(document: dict) -> str:
    stocks = _rows(document.get("stocks"))
    entry_counts = Counter(_axis(stock, "entry") for stock in stocks)
    economic_counts = Counter(_axis(stock, "new_buyer") for stock in stocks)
    counts = []
    for values, label in ((("REVIEW", "REVIEW_NOW", "ENTRY_REVIEW"), "신규 검토"), (("CONDITIONAL", "CONDITIONAL_ENTRY"), "조건부 진입"), (("WAIT",), "진입 대기"), (("AVOID",), "신규 회피")):
        count = sum(entry_counts[value] for value in values)
        counts.append(f'<div class="metric"><label>{label}</label><b>{count}</b></div>')
    attractive = [stock for stock in stocks if _axis(stock, "new_buyer") == "ATTRACTIVE"]
    holder = [stock for stock in stocks if _axis(stock, "holder") in {"REVIEW", "REDUCE", "SELL"}]
    econ_line = ' · '.join(f'{key} {economic_counts[key]}' for key in ("ATTRACTIVE", "WAIT", "AVOID"))
    if document.get('kind') == 'preopen':
        from app.services.preopen_collection_report import report_event_note, opening_reference_only
        note = report_event_note(document)
        changes = document.get('opening_changes')
        lines = _texts(changes) if isinstance(changes,list) else (['보존 장전 원문 인용', *_texts(document.get('retained_opening_changes'))] if document.get('retained_opening_changes') else ['구조화 자료 미포함 · 장전 원문 참조'])
        opening_actions = [f"{_stock_name(stock)} · {_text(_mapping(stock.get('opening_assessment')).get('action'))}" for stock in stocks if _text(_mapping(stock.get('opening_assessment')).get('action'))]
        alert = '직전 정규 분석 미확보 · 과거 판단 참고용' if opening_reference_only(document) else ''
        notices = ''.join(f'<p class="report-limit">{_e(item)}</p>' for item in (alert, note) if item)
        extra = '<div class="card"><h3>오늘의 투자 대응</h3>'+notices+''.join(f'<p>{_e(line)}</p>' for line in opening_actions or (['보존 장전 원문 인용', *_texts(document.get('retained_opening_actions'))] if document.get('retained_opening_actions') else ['장전 확인 자료 미포함 · 기존 정규 판단 참조']))+'<details><summary>공시·뉴스 확인 사항</summary>'+''.join(f'<p>{_e(line)}</p>' for line in lines or [note or '표시할 확인 사항 없음 · 조회 범위 별도 참조'])+'</details></div>'
    else:
        change = _mapping(document.get('decision_changes'))
        if document.get('kind')=='regular' and change.get('status')=='COMPARED':
            lines = _texts(change.get('lines')) or ['비교 가능 종목의 판단 축 변경 없음']
            extra = '<div class="card"><h3>주요 판단 변경</h3><p class="small">'+_e(f"{change.get('previous_completed')} 대비 · 비교 {change.get('compared')}/{len(stocks)}종목" + (' · 일부 이전 판단 축 구조화 미확보, 해당 축 제외' if change.get('skipped_axes') else ''))+'</p>'+''.join(f'<p>{_e(line)}</p>' for line in lines)+'</div>'
            if revisions := _texts(change.get('same_day_observations')):
                extra += ('<details><summary>'+_e(change['previous_completed'])+' 동일 거래일 자료 차이</summary>'
                          '<p>직전 정규 보존값 → 이번 원본의 같은 거래일 값입니다. 두 회차의 등락이 아닙니다. '
                          '이전 판단은 당시 자료를 유지하고 이번 분석은 이번 원본을 사용합니다.</p>'
                          + ''.join(f'<p>{_e(line)}</p>' for line in revisions)+'</details>')
        else:
            extra = '<div class="card"><h3>주요 판단 변경</h3><p class="small">직전 적격 정규 비교 자료 미확보</p></div>' if document.get('kind')=='regular' else ''
    return (
        '<section id="decision"><h2>02 · 신규·보유 판단</h2>'
        '<p class="report-axis-hint">경제적 신규 매력과 현재 진입 행동은 별도 판단입니다.</p>'
        f'<div class="counts report-counts">{"".join(counts)}</div>'
        f'<div class="report-comparison-note">경제적 신규 매력 · {_e(econ_line)}</div>'
        '<div class="priority"><div class="card"><h3>경제적 매력</h3><span class="small">ATTRACTIVE · 현재 진입 조건 별도</span>'
        f'<div class="names">{_stock_links(attractive)}</div></div>'
        '<div class="card"><h3>보유 재검토</h3><span class="small">기업 기준 판단 · 개인 비중·목적 별도</span>'
        f'<div class="names">{_stock_links(holder)}</div></div></div>{extra}</section>'
    )


def _price_text(stock: dict) -> str:
    prices = _mapping(stock.get("prices"))
    for key in ("current_text", "price_text", "display"):
        if _text(prices.get(key)):
            return _text(prices[key])
    current = prices.get("current")
    if isinstance(current, dict):
        return _display(current)
    return _display({"value": current, "unit": prices.get("currency")})


def _flags(stock: dict) -> str:
    return ' '.join(f'{key}-{_axis(stock, key)}' for key in ("overall", "valuation", "new_buyer", "entry", "holder"))


def _entry_text(stock: dict) -> str:
    for key in ("action_text", "entry_text", "action"):
        text = _text(stock.get(key))
        if text:
            return text
    reasons = _mapping(stock.get("reasons"))
    return _text(reasons.get("entry")) or _text(reasons.get("action"))


def _comparison_section(document: dict) -> str:
    rows, cards = [], []
    stocks = _rows(document.get("stocks"))
    for stock in stocks:
        name, ticker = _stock_name(stock), str(stock.get("ticker") or "")
        search = f'{name} {ticker}'.lower()
        attrs = f'data-search="{_e(search)}" data-flags="{_e(_flags(stock))}"'
        link = f'<a data-stock-link href="#{_e(_anchor(ticker))}">{_e(name)}</a><span class="ticker">{_e(ticker)}</span>'
        axes = ''.join(f'<td>{_pill(_axis(stock, axis), axis=axis)}</td>' for axis in ("overall", "valuation", "new_buyer", "entry", "holder"))
        rows.append(f'<tr data-stock-row="desktop" {attrs}><td>{link}</td><td class="price">{_e(_price_text(stock))}</td>{axes}</tr>')
        axis_tags = ''.join(f'<span>{_e(_AXIS_LABELS[axis])} {_pill(_axis(stock, axis), axis=axis)}</span>' for axis in ("overall", "valuation", "new_buyer", "entry", "holder"))
        cards.append(
            f'<article class="mobile-row" data-stock-row="mobile" {attrs}><div class="rowhead"><div>{link}</div><span>{_e(_price_text(stock))}</span></div>'
            f'<div class="report-axes-small">{axis_tags}</div>'
            f'<div class="report-card-limit">{_e(_entry_text(stock))}</div></article>'
        )
    headers = ''.join(f'<th scope="col">{_e(_AXIS_LABELS[axis])}</th>' for axis in ("overall", "valuation", "new_buyer", "entry", "holder"))
    return (
        '<section id="compare"><h2>03 · 종목 비교</h2>'
        '<div class="toolbar"><input id="stock-query" type="search" placeholder="종목명·티커 검색" aria-label="종목명 또는 티커 검색" autocomplete="off">'
        '<select id="stock-filter" aria-label="판단 필터"><option value="all">전체 종목</option><option value="new_buyer-ATTRACTIVE">경제적 매력</option>'
        '<option value="entry-WAIT">진입 대기</option><option value="entry-AVOID">신규 회피</option><option value="holder-REVIEW">보유 재검토</option></select></div>'
        f'<div id="shown-count" class="small" aria-live="polite">{len(stocks)}종목 표시</div>'
        '<div class="card compare desktop-table"><table><thead><tr><th scope="col">종목</th><th scope="col">기준가격</th>'
        f'{headers}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
        f'<div class="mobile-list">{"".join(cards)}</div></section>'
    )


def _disclosure(title: str, text: str, *, css: str = "", source: dict | None = None) -> str:
    if not text:
        return ""
    refs = _source_note(source, include_ref=True) if source else ""
    return f'<details class="{_e(css)}"><summary>{_e(title)}</summary><div class="inner"><p class="report-fulltext">{_e(text)}</p>{refs}</div></details>'


def _macro_section(document: dict) -> str:
    market = _mapping(document.get("market_data"))
    rates = _rows(market.get("rates"))
    other = _rows(market.get("other"))
    reasons = _mapping(market.get("reasons")) or _mapping(market.get("interpretation"))
    evidence = ''.join(_disclosure(_REASON_LABELS.get(key, key), _text(value), source=value if isinstance(value, dict) else None) for key, value in reasons.items())
    metrics = ''.join(_kpi(row) for row in rates + other + [r for r in _rows(market.get('fx')) if r.get('series')=='DTWEXBGS'])
    shown_night = opening_night_rows(document) if document.get('kind')=='preopen' and document.get('market')=='kr' else []
    ref_night = [r for r in _rows(market.get('night_futures')) if r not in shown_night]
    reference = ('<details class="card"><summary>다른 세션 참고 · 국내 야간선물</summary>'+_night_futures(ref_night)+'</details>') if ref_night else ''
    shown_futures = us_opening_futures(document) if document.get('kind')=='preopen' and document.get('market')=='us' else []
    remaining = [r for r in _rows(market.get('opening_futures')) if r not in shown_futures]
    if remaining:
        reference += '<details class="card"><summary>장전 선물 관측 · 시장·계약 기준 별도 확인</summary><div class="v2-grid two">'+''.join(_kpi(r)+'<div class="v2-mini-note">동일 계약 비교 미확보</div>' for r in remaining)+'</div></details>'
    return (
        '<section id="market"><h2>04 · 시장·경제 근거</h2>'
        '<p class="sectionnote">각 지표의 관측일과 비교 단위를 함께 표시합니다.</p>'
        f'<div class="v2-grid macro-grid">{metrics}</div>{reference}'
        f'<div class="card report-market-evidence">{evidence or _empty("구조화된 시장 해석은 원문에서 확인")}</div></section>'
    )


def _valuation(stock: dict) -> str:
    rows = _rows(stock.get("valuation"))
    if not rows:
        return _empty("적격 가치평가 배수 표시자료 미확보")
    output = []
    for row in rows:
        label = row.get("label") or row.get("metric") or "배수"
        notes = []
        if row.get('price_basis') == 'OFFICIAL_CURRENT_MULTIPLE':
            label = '공시 기준 '+str(label)
            notes.append('공시 기준 산출값 · 별도 공급자 배수와 산식 구분')
        if row.get("reference_only") is True:
            notes.append("참고값 · 가치평가 근거에서 제외")
        notes.extend(_texts(row.get("limitations")))
        notes.extend(_texts(row.get("note")))
        note = f'<div class="report-limit">{_e(" · ".join(dict.fromkeys(notes)))}</div>' if notes else ""
        numeric = _decimal(row.get("value"))
        display = _display(row)
        if numeric is not None:
            prominent = _display({"value": row["value"], "unit": row.get("unit")}, digits=2)
        else:
            prominent = "수치·기준 확인" if len(display) > 35 else display
        if row.get('price_basis') == 'OFFICIAL_CURRENT_MULTIPLE' and row.get('provider_comparison_display'):
            display = '별도 공급자 표시값 · ' + row['provider_comparison_display']
        elif row.get('price_basis') == 'OFFICIAL_CURRENT_MULTIPLE' and any(x in display for x in ('Kiwoom snapshot','Finnhub','공급자')):
            display = '별도 공급자 표시값 · ' + display
        full_line = f'<div class="small report-valuation-line">{_e(display)}</div>' if display != prominent else ""
        output.append(f'<div class="metric"><label>{_e(label)}</label><b>{_e(prominent)}</b>{full_line}{_source_note(row, include_note=False)}{note}</div>')
    return '<div class="metrics report-valuation">' + ''.join(output) + '</div>'


def _financial_pairs(stock: dict) -> str:
    pairs = _rows(stock.get("financial_pairs"))
    if not pairs:
        return ""
    tiles = []
    for pair in pairs:
        previous = _mapping(pair.get("previous"))
        current = _mapping(pair.get("current"))
        values = [_decimal(row.get("value")) for row in (previous, current)]
        maximum = max((abs(v) for v in values if v is not None), default=Decimal(1)) or Decimal(1)
        signed = any(v is not None and v < 0 for v in values)
        bars = []
        for name, title, row, value in (("previous", "전기", previous, values[0]), ("current", "당기", current, values[1])):
            period = row.get("period") or row.get("period_label") or row.get("date") or "기간 미확보"
            if isinstance(period, dict):
                period = " ~ ".join(str(period.get(k) or "") for k in ("start", "end")).strip(" ~") or "기간 미확보"
            label = title
            effective_unit = row.get("display_unit") or row.get("unit") or pair.get("unit")
            raw = _decimal(row.get("value"))
            digits = 0 if effective_unit in {"KRW/share", "원/주"} and raw is not None and raw == raw.to_integral_value() else 2
            display = _display({**row, "unit": row.get("unit") or pair.get("unit")}, digits=digits)
            width = abs(value) / maximum * (50 if signed else 100) if value is not None else Decimal(0)
            left = (Decimal(50) - width if value is not None and value < 0 else Decimal(50)) if signed else Decimal(0)
            color = "negative" if value is not None and value < 0 else name
            bars.append(
                '<div class="v2-pairbar"><div class="v2-barlabel">'
                f'<span>{_e(label)}<small class="report-pair-period">{_e(period)}</small></span><b>{_e(display)}</b></div>'
                f'<div class="v2-fin-track{" signed" if signed else ""}" aria-hidden="true"><i class="{color}" style="--w:{width:.5f}%;--x:{left:.5f}%"></i></div></div>'
            )
        header = f'<div class="v2-fin-head"><b>{_e(pair.get("label") or pair.get("metric"))}</b>'
        if pair.get("change_pct") is not None:
            header += _delta(pair)
        header += '</div>'
        basis = _basis(str(pair.get("basis") or ""))
        source_note = _source_note(pair, include_ref=True)
        tiles.append(f'<div class="v2-fin-tile">{header}<small>{_e(basis)}</small>{"".join(bars)}{source_note}</div>')
    # Select a small cross-metric display, preserving every original comparison.
    # A later period start at the same end denotes the shorter reported period;
    # this is date ordering only, not period normalization or annualization.
    priorities = {name: idx for idx, name in enumerate(("revenue", "bank_net_revenue", "operating_income", "basic_eps", "diluted_eps", "operating_cash_flow", "ppe_capex_cash_outflow"))}
    selected_by_metric: dict[str, int] = {}
    def period_order(index: int) -> tuple[str, str]:
        period = _mapping(_mapping(pairs[index].get("current")).get("period"))
        return str(period.get("end") or ""), str(period.get("start") or "")
    for index, pair in enumerate(pairs):
        metric = str(pair.get("metric") or pair.get("label") or index)
        previous_index = selected_by_metric.get(metric)
        if previous_index is None or period_order(index) > period_order(previous_index):
            selected_by_metric[metric] = index
    chosen = [index for _, index in sorted(selected_by_metric.items(), key=lambda item: (priorities.get(item[0], 99), item[1]))][:4]
    remaining = [index for index in range(len(tiles)) if index not in chosen]
    visible = '<div class="v2-grid two report-fin-primary">' + ''.join(tiles[index] for index in chosen) + '</div>'
    more = '<details class="report-fin-more"><summary>실적 비교 더보기 · ' + str(len(remaining)) + '개</summary><div class="v2-grid two">' + ''.join(tiles[index] for index in remaining) + '</div></details>' if remaining else ''
    return '<section class="v2-financial"><h3>실적 비교</h3><div class="v2-mini-note">공시 기간·단위·주당 기준을 유지한 비교</div>' + visible + more + '</section>'


def _material_financials(stock: dict) -> str:
    """Keep accepted reported amounts and point-in-time balances distinct."""
    rows = [r for r in _rows(stock.get("material_financials"))
            if r.get("scope") == "REPORTED_CONTEXT_NOT_NEW_VALUATION_OR_DECISION"]
    if not rows:
        return ""
    tiles = []
    for row in rows:
        current, previous = (_mapping(row.get(side)) for side in ("current", "previous"))
        period = _mapping(current.get("period"))
        instant = period.get("role") == "point_in_time"
        title = row.get("label") or row.get("metric")
        if row.get("subject"):
            title = f'{row["subject"]} · {title}'
        current_label = ("공시 표기 기간 · 산정 기간 미확정" if period.get("role") == "reported_period_label_only"
                         else "기준일 관측" if instant else "보고기간")
        def line(label, value):
            return (f'<div class="v2-barlabel"><span>{_e(label)}'
                    f'<small class="report-pair-period">{_e(value.get("label"))}</small></span>'
                    f'<b>{_e(_display(value, digits=2))}</b></div>')
        content = line(current_label, current)
        if previous:
            comparison_label = {"EARLIER_REPORTED_BALANCE": "이전 공시 시점",
                                "EARLIER_REPORTED_LABEL": "이전 공시 표기 · 산정 기간 미확정"}.get(
                                    row.get("comparison_kind"), "같은 공시 비교기간")
            content += line(comparison_label, previous)
        basis = {"sec_companyfacts_entity_wide": "발행기업 전체",
                 "consolidated": "연결재무제표", "business_section": "공시 표의 명시된 대상"}.get(
                     row.get("basis"), row.get("basis"))
        note = ' · '.join(str(v) for v in (basis, row.get("filing_date"), row.get("source_document_id")) if v)
        if row.get("notes"):
            note += ' · ' + ' · '.join(_texts(row["notes"]))
        refs = {**row, "source_ref": row.get("source_refs") or row.get("source_ref")}
        tiles.append(f'<div class="v2-fin-tile"><div class="v2-fin-head"><b>{_e(title)}</b></div>'
                     f'<small>{_e(note)}</small>{content}{_source_note(refs, include_ref=True, include_note=False)}</div>')
    caution = "원문 관측값 · 가치평가 또는 정상화 이익을 새로 계산하지 않음"
    if any(row.get("metric") in {"cash_dividends_declared", "cash_dividends_paid", "dividends_payable_current"} for row in rows):
        caution += " · 배당 결의액·현금 지급액·기말 미지급금은 별개이며 합산·차감하지 않음"
    if any(row.get("metric") in {"loan_lease_other_loss_provision", "credit_loss_provision_reported"} for row in rows):
        caution += " · 중복 가능성이 있는 보고 충당금 항목은 합산하지 않음"
    primary = {}
    for index, row in enumerate(rows):
        primary.setdefault((row.get("metric"), row.get("subject")), index)
    chosen = list(primary.values())[:4]
    remaining = [index for index in range(len(tiles)) if index not in chosen]
    visible = '<div class="v2-grid two report-fin-primary">' + ''.join(tiles[index] for index in chosen) + '</div>'
    more = ('<details class="report-fin-more"><summary>관련 공시 수치 더보기 · ' + str(len(remaining))
            + '개</summary><div class="v2-grid two">' + ''.join(tiles[index] for index in remaining) + '</div></details>') if remaining else ''
    return f'<section class="v2-financial"><h3>주요 공시 재무수치</h3><div class="v2-mini-note">{_e(caution)}</div>{visible}{more}</section>'


def _price_observation(prices: dict, key: str) -> dict:
    value = prices.get(key)
    if isinstance(value, dict):
        return value
    return {"value": value, "unit": prices.get("currency")}


def _money(value: Any, currency: Any) -> str:
    digits = 0 if currency == "KRW" else 2 if currency == "USD" else None
    number = _number(value, digits)
    if number == _MISSING:
        return number
    unit = _unit(currency)
    return number + (" " + unit if unit else "")


def _price_map(prices: dict) -> str:
    if prices.get("chart_available") is not True and prices.get("visualization_allowed") is not True:
        return ""
    support = _mapping(prices.get("support"))
    current = _decimal(_price_observation(prices, "current").get("value"))
    stop = _decimal(_price_observation(prices, "invalidation").get("value"))
    target = _decimal(_price_observation(prices, "target").get("value"))
    low, high = _decimal(support.get("low")), _decimal(support.get("high"))
    if any(v is None for v in (current, stop, target, low, high)) or low > high:
        return ""
    barriers = _rows(prices.get("barriers"))
    values = [current, stop, target, low, high]
    for barrier in barriers:
        values.extend(v for k in ("low", "high") if (v := _decimal(barrier.get(k))) is not None)
    minimum, maximum = min(values), max(values)
    if minimum == maximum:
        return ""
    span = maximum - minimum
    def x(value: Decimal) -> Decimal:
        return Decimal(50) + (value - minimum) / span * Decimal(620)
    bands = [f'<rect class="map-support" x="{x(low):.2f}" y="73" width="{max(x(high)-x(low), Decimal(1)):.2f}" height="34" rx="3"/>']
    for barrier in barriers:
        a, b = _decimal(barrier.get("low")), _decimal(barrier.get("high"))
        if a is not None and b is not None and a <= b:
            bands.append(f'<rect class="map-barrier" x="{x(a):.2f}" y="68" width="{max(x(b)-x(a), Decimal(1)):.2f}" height="44" rx="3"/>')
    marks = []
    for value, label, css, y, text_y in ((stop, "무효화", "stop", 68, 29), (current, "기준가격", "current", 113, 143), (target, "목표 저항", "target", 68, 29)):
        xx = x(value)
        anchor = "start" if xx < 160 else "end" if xx > 560 else "middle"
        marks.append(f'<line class="map-{css}" x1="{xx:.2f}" y1="{y}" x2="{xx:.2f}" y2="90"/><circle class="map-{css}" cx="{xx:.2f}" cy="90" r="4"/>')
        # Alternating labels avoid two overlapping marks being presented as one.
        if label == "목표 저항":
            text_y = 52
        marks.append(f'<text x="{xx:.2f}" y="{text_y}" text-anchor="{anchor}" font-size="12">{label} {_e(_money(value, prices.get("currency")))}</text>')
    return (
        '<svg class="report-price-map" viewBox="0 0 720 165" role="img" aria-label="수락된 기준가격·지지·무효화선·목표 저항의 상대 위치">'
        '<title>가격 조건 위치도</title><desc>기존 수락값의 위치를 표시하며 투자 판단이나 손익비를 새로 계산하지 않습니다.</desc>'
        f'<line class="map-axis" x1="50" y1="90" x2="670" y2="90"/>{"".join(bands)}{"".join(marks)}</svg>'
        '<div class="report-map-legend"><span>지지 구간</span><span class="barrier">중간 장벽</span><span class="stop">무효화</span><span class="target">목표 저항</span></div>'
    )


def _prices(stock: dict) -> str:
    prices = _mapping(stock.get("prices"))
    support = _mapping(prices.get("support"))
    support_text = _text(prices.get("support_text")) or _text(support.get("label"))
    if not support_text:
        if _decimal(support.get("low")) is not None and _decimal(support.get("high")) is not None:
            support_text = _money(support["low"], prices.get("currency")) + '–' + _money(support["high"], prices.get("currency"))
        else:
            support_text = _MISSING
    rr = prices.get("rr")
    if isinstance(rr, dict):
        rr_text = _display(rr)
    elif _text(prices.get("rr_text")):
        rr_text = _text(prices["rr_text"])
    elif (number := _decimal(rr)) is not None:
        # Match the accepted small-RR display contract; preserve the raw value.
        rr_text = '0.01배 미만' if 0 < number < Decimal('.01') else _number(number, 2) + '배'
    else:
        rr_text = "미산출"
    cells = [("기준가격", _price_text(stock)), ("관찰 지지", support_text)]
    for key, label in (("invalidation", "무효화 참고선"), ("target", "기준 시나리오 저항")):
        explicit = _text(prices.get(key + "_text"))
        observation = _price_observation(prices, key)
        value_text = explicit or _money(observation.get("value"), prices.get("currency"))
        cells.append((label, value_text))
    recent = _mapping(prices.get('completed_observation'))
    if (recent.get('scope')=='OBSERVATION_ONLY' and prices.get('reference_date')
            and recent.get('as_of') == prices['reference_date'] and recent.get('currency') == prices.get('currency')
            and _decimal(recent.get('recent_low')) is not None):
        cells.append(('일봉 관측 저점 · '+str(recent.get('day')), _money(recent['recent_low'], prices.get('currency'))))
    cells.append(("기준가격 손익비", rr_text))
    rr2 = _text(prices.get("rr2_text")) or _text(prices.get("rr2"))
    if rr2:
        cells.append(("지지 진입 가정 RR≥2", rr2))
    grid = '<div class="pricegrid">' + ''.join(f'<div><label>{_e(label)}</label><b>{_e(value)}</b></div>' for label, value in cells) + '</div>'
    limits = _texts(prices.get("limitations"))
    if prices.get("rr_reason"):
        limits.append(str(prices["rr_reason"]))
    if _text(prices.get("rr_basis")):
        limits.append(_text(prices["rr_basis"]))
    barriers = []
    for row in _rows(prices.get("barriers")):
        text = _text(row.get("display"))
        if not text and row.get("low") is not None and row.get("high") is not None:
            text = _money(row["low"], prices.get("currency")) + '–' + _money(row["high"], prices.get("currency"))
        role = row.get("role_label") or row.get("role") or "역할 미확정"
        role = {"ROLE_TRANSITION_UNCONFIRMED": "역할 전환 미확정"}.get(role, role)
        timeframe = {"daily": "일봉", "weekly": "주봉", "monthly": "월봉"}.get(row.get("timeframe"), row.get("timeframe"))
        barriers.append(" · ".join(str(x) for x in (row.get("label") or "중간 장벽", text, timeframe, role) if x))
    notes = ''.join(f'<div class="report-quality">{_e(line)}</div>' for line in limits + barriers)
    basis = _basis(str(prices.get("price_basis") or ""))
    reference = " · ".join(str(x) for x in (prices.get("reference_date"), basis) if x)
    return f'<section class="report-section"><h3>가격·진입 조건</h3><div class="report-time">{_e(reference)}</div>{_price_map(prices)}{grid}{notes}<div class="risknote">무효화선은 완료봉 기준 참고선입니다. 실제 실행가격·손실은 갭 등에 따라 달라집니다.</div></section>'


def _detail_sections(stock: dict, seen: set[str]) -> str:
    groups: dict[str, list[dict]] = {}
    for row in _rows(stock.get("sections")):
        text = _text(row)
        if not text or text in seen:
            continue
        seen.add(text)
        group = str(row.get("section") or row.get("label") or "상세 근거")
        group = _REASON_LABELS.get(group, group)
        groups.setdefault(group, []).append(row)
    output = []
    for title, rows in groups.items():
        content = []
        for row in rows:
            label = row.get("label")
            heading = f'<h4>{_e(label)}</h4>' if label and label != title else ""
            content.append(f'{heading}<p class="report-fulltext">{_e(_text(row))}</p>{_source_note(row, include_ref=True, include_note=False)}')
        output.append(f'<details><summary>{_e(title)}</summary><div class="inner">{"".join(content)}</div></details>')
    return ''.join(output)


def _opening_card(stock: dict) -> str:
    assessment = _mapping(stock.get("opening_assessment"))
    observation = _mapping(stock.get("opening_observation"))
    heading = "장전 확인"
    if observation.get("synthetic_price") is True:
        heading = "합성 장전 가격 · 시험"
    if not assessment:
        return '<section class="v2-panel report-opening"><h3>장전 확인</h3>' + _empty("장전 확인 자료 미포함 · 기존 정규 판단 참조") + '</section>'
    state = _text(assessment.get("state"))
    action = _text(assessment.get("action"))
    rows = [f'<section class="v2-panel report-opening"><h3>{heading}</h3>']
    rows.append(f'<div class="report-opening-state">{_e(state)}</div>')
    if observation.get("confirmed") is True and _decimal(observation.get("value")) is not None:
        rows.append(f'<div class="v2-kpi"><span class="v2-label">확인된 장전 가격</span><b>{_e(_money(observation["value"], observation.get("currency")))}</b>')
        if observation.get("close_change_pct") is not None:
            raw_only = _mapping(observation.get("comparison_reference")).get("scope") == "RAW_PRICE_DIFFERENCE_ONLY"
            label = '무조정 정규 종가 대비' if raw_only else '기준 종가 대비'
            rows.append('<span class="v2-label">' + label + '</span>' + _delta({"change_pct": observation["close_change_pct"]}))
            if raw_only:
                rows.append('<div class="v2-mini-note">권리변동 미반영 · 조정 차트·RR 비교 보류</div>')
        if observation.get("rr_label"):
            rows.append(f'<div class="v2-mini-note">장전 참고 RR {_e(observation["rr_label"])}</div>')
        rows.append('</div>')
        if observation.get("price_line"):
            rows.append(_disclosure("장전 가격 상세", _text(observation["price_line"])))
        elif observation.get("observed_at"):
            rows.append(f'<div class="report-time">관측 {_e(observation["observed_at"])}</div>')
    else:
        rows.append('<div class="report-no-data">장전 실제 가격 미확인</div>')
    if action:
        rows.append(f'<div class="report-limit">{_e(action)}</div>')
    if assessment.get("base_is_current") is False:
        rows.append('<div class="report-limit">이전 기준일 정규 판단 · 이번 개장일 적용 여부 별도 확인</div>')
    rows.append('</section>')
    return ''.join(rows)


def _stock_details(document: dict) -> str:
    output = ['<section id="details"><h2>05 · 상세 분석</h2>']
    for stock in _rows(document.get("stocks")):
        ticker, name = stock.get("ticker"), _stock_name(stock)
        axis_cells = []
        for axis in ("overall", "valuation", "new_buyer", "holder"):
            axis_cells.append(f'<div class="axis"><label>{_e(_AXIS_LABELS[axis])}</label>{_pill(_axis(stock,axis),axis=axis)}</div>')
        action = _entry_text(stock)
        action_items = ''.join(f'<li>{_e(part.strip())}</li>' for part in action.split(' · ') if part.strip())
        no_base = document.get("kind") == "preopen" and stock.get("status") == "NO_BASE_ANALYSIS"
        entry_label = "첫 정규 분석 대기" if no_base else (
            "정규 판단 재사용 · 진입 행동" if document.get("kind") == "preopen" else "현재 진입 행동")
        axis_cells.append(f'<div class="axis action"><label>{entry_label}</label>{_pill(_axis(stock,"entry"),axis="entry")}<ul class="report-actions">{action_items}</ul></div>')
        limits = _texts(stock.get("limitations"))
        limit_block = '<div class="report-limit"><ul>' + ''.join(f'<li>{_e(text)}</li>' for text in dict.fromkeys(limits)) + '</ul></div>' if limits else ''
        reasons = _mapping(stock.get("reasons"))
        disclosures = []
        seen_texts = set()
        for key, value in reasons.items():
            if key in {"action", "entry"} and _text(value) == action:
                continue
            text = "\n".join(_texts(value)) if isinstance(value, list) else _text(value)
            if text:
                seen_texts.add(text)
                title = _REASON_LABELS.get(key, key)
                disclosures.append(_disclosure(title, text, source=value if isinstance(value,dict) else None))
        structured_sections = _detail_sections(stock, seen_texts)
        output.append(
            f'<details class="stock" id="{_e(_anchor(ticker))}"><summary><div class="report-stock-summary"><div class="stock-title">{_e(name)}</div><span class="ticker">{_e(ticker)}</span>'
            f'<div class="pills">{_pill(_axis(stock,"entry"),axis="entry")}<span class="small">보유 {_e(_axis(stock,"holder"))}</span></div></div>'
            f'<div class="stock-price">{_e(_price_text(stock))}</div></summary><div class="inner">'
            f'<div class="report-time">판단 기준 {_e("미확보" if no_base else stock.get("decision_basis_session") or document.get("completed") or "미확보")}</div>'
            f'{_opening_card(stock) if document.get("kind") == "preopen" else ""}'
            f'<div class="report-axis-grid">{"".join(axis_cells)}</div>{limit_block}'
            f'<section class="report-section"><h3>가치평가 배수</h3>{_valuation(stock)}</section>'
            f'{_financial_pairs(stock)}{_material_financials(stock)}{_prices(stock)}'
            f'<div class="report-reasons">{"".join(disclosures)}{structured_sections}</div>'
            '<a class="toplink" href="#compare">종목 비교로 ↑</a></div></details>'
        )
    output.append('</section>')
    return ''.join(output)


def _original_section(document: dict) -> str:
    originals = _rows(document.get("original_messages"))
    output = ['<section id="data"><h2>06 · 자료 범위·원문</h2><div class="card">']
    notes = _texts(document.get("limitations"))
    for key, label in (("missing_subjects", "상세 분석 미포함"), ("excluded_subjects", "비교 제외")):
        values = document.get(key)
        if isinstance(values, list) and values:
            notes.append(label + " · " + " / ".join(str(v.get("ticker") or v.get("subject") or v) if isinstance(v,dict) else str(v) for v in values))
    if notes:
        output.append('<div class="report-limit"><ul>' + ''.join(f'<li>{_e(note)}</li>' for note in notes) + '</ul></div>')
    output.append(f'<p class="report-source-summary">보존 분석 문안 {len(originals)}개 · 수치·판단의 원문 확인</p>')
    for message in originals:
        title = message.get("label") or message.get("message_id") or "분석 원문"
        text = message.get("text")
        if not isinstance(text, str):
            continue
        output.append(f'<details class="raw"><summary>{_e(title)}</summary><div class="inner"><pre class="original">{_e(text)}</pre></div></details>')
    retained = _rows(document.get("regular_original_messages"))
    if retained:
        output.append('<h3>재사용한 정규 판단 원문</h3>')
        for message in retained:
            title = message.get("label") or message.get("message_id") or "정규 분석 원문"
            text = message.get("text")
            if isinstance(text, str):
                output.append(f'<details class="raw"><summary>{_e(title)}</summary><div class="inner"><pre class="original retained-regular">{_e(text)}</pre></div></details>')
    output.append('</div></section>')
    return ''.join(output)


def render_report_html(document: dict) -> str:
    """Return one UTF-8-compatible standalone HTML document without side effects.

    Expected document version: ``investor-report-v1``. The renderer reads no
    financial source and cannot refresh/reaccept results. Callers own output
    persistence and delivery. Missing observations stay visibly unavailable.
    """
    if not isinstance(document, dict):
        raise TypeError("report_document_must_be_mapping")
    if document.get("version") != "investor-report-v1":
        raise ValueError("unsupported_investor_report_document_version")
    css = (_ASSETS / "investor_report.css").read_text(encoding="utf-8")
    script = (_ASSETS / "investor_report.js").read_text(encoding="utf-8")
    market = str(document.get("market") or "")
    market_label = {"kr": "한국", "us": "미국"}.get(market, "시장")
    kind_label = {"regular": "정규", "preopen": "장전", "research": "개별"}.get(document.get("kind"), "분석")
    title = f'Thesis Monitor · {market_label} {kind_label} 리서치'
    completed = str(document.get("completed") or "기준일 미확보")
    stocks = _rows(document.get("stocks"))
    metadata = (f"개장일 {document.get('opening_session') or '미확보'} · 기준 정규 {completed} · 대상 {len(stocks)}종목" if document.get('kind')=='preopen' else f'{completed} 완료장 · 분석 {len(stocks)}종목')
    badges = []
    if document.get("no_send") is True or document.get("NO_SEND") is True:
        badges.append("NO_SEND")
    if document.get("quality_comparison") is True:
        badges.append("보존 Source QC")
    badges.extend(_texts(document.get("context_labels")))
    if _text(document.get("basis_note")):
        badges.append(_text(document["basis_note"]))
    badges.append("관측·기준가격 시점 별도 표시")
    sections = ''.join((
        _market_section(document), _decision_section(document), _comparison_section(document),
        _macro_section(document), _stock_details(document), _original_section(document),
    ))
    footer = _text(document.get("source_description")) or "수락된 분석 결과의 구조화된 값과 근거를 표시합니다."
    return (
        '<!doctype html><html lang="ko"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="referrer" content="no-referrer">'
        '<meta name="thesis-monitor-report-version" content="investor-report-v1">'
        f'<title>{_e(title)}</title><style>{css}</style></head>'
        f'<body id="top" class="{_e(market)}-report"><header><div class="brand">THESIS MONITOR / RESEARCH</div>'
        f'<h1>{_e(market_label)} {_e(kind_label)} 리서치</h1><div class="meta">{_e(metadata)}</div>'
        '<div class="report-context">' + ''.join(f'<span>{_e(label)}</span>' for label in badges) + '</div></header>'
        '<nav aria-label="보고서 목차"><div><a href="#brief">시장 브리핑</a><a href="#decision">신규·보유</a><a href="#compare">종목 비교</a>'
        '<a href="#market">시장·경제</a><a href="#details">상세 분석</a><a href="#data">자료·원문</a></div></nav>'
        f'<main>{sections}<footer>{_e(footer)}</footer></main>'
        f'<script>{script}</script></body></html>'
    )
