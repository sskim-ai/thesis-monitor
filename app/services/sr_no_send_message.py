"""Compose archived NO-SEND text with validated, display-only S/R evidence."""

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from app.services.detailed_stock_message_v2 import selected_support_row
from app.services.price_structure_v3_renderer_service import (
    PriceStructureRender, _TIMEFRAME_LABELS, _VISIBLE_SR_LABELS, validate_price_structure_render,
)
from app.services.price_structure_wave_fibonacci_v3_service import format_technical_price_zone


def _original(original, ticker, *, embedded_research=False):
    suffix = f"({ticker})"
    if embedded_research:
        suffix += " · 미발송 연구"
    if (not original or "\r" in original
            or not original.splitlines()[0].endswith(suffix)):
        raise ValueError("sr_no_send_original_subject_mismatch")


def _price_block(original):
    marker = "\n\n현재 가격 구조\n"
    if original.count(marker) != 1:
        raise ValueError("sr_no_send_price_section_not_unique")
    prefix, _, body = original.partition(marker)
    price, separator, tail = body.partition("\n\n")
    if not price or not separator or not tail:
        raise ValueError("sr_no_send_price_section_incomplete")
    return prefix + marker + price, separator + tail


def _checked(text):
    if len(text.encode("utf-16-le")) // 2 > 4096:
        raise ValueError("sr_no_send_telegram_length_exceeded")
    return text


def compose_accepted_support(original, *, packet, source, entries, tactical_choice, timing):
    _original(original, packet.ticker)
    if (timing.get("state") != "WAIT_FOR_ZONE"
            or f"판단 기준일: {packet.assessment_date}" not in original.splitlines()
            or original.splitlines().count("진입 시점: WAIT_FOR_ZONE") != 1
            or "진입 관찰 지지 구간(" in original):
        raise ValueError("sr_no_send_accepted_timing_or_duplicate")
    row = selected_support_row(packet, source, entries, tactical_choice, timing)
    if row is None:
        raise ValueError("sr_no_send_accepted_numeric_registry_unqualified")
    prefix, tail = _price_block(original)
    return _checked(prefix + "\n" + row.text + tail), row


def _number(value):
    try:
        number = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError("sr_no_send_invalid_bound") from error
    if not number.is_finite() or number <= 0:
        raise ValueError("sr_no_send_invalid_bound")
    return number


def _dated_section(*, ticker, chart_session, origin_at, basis_close, completed, section, bindings):
    origin = datetime.fromisoformat(origin_at)
    day = date.fromisoformat(chart_session)
    if (origin.utcoffset() is None or origin.astimezone(ZoneInfo("Asia/Seoul")).date() < day
            or type(completed.get("daily")) is not int or completed["daily"] <= 0):
        raise ValueError("sr_no_send_dated_source_clock_or_completion")
    anchor = _number(basis_close)
    expected = [f"{chart_session} 차트 기준 참고 지지/저항"]
    ids = []
    for row in bindings:
        semantic = row.get("semantic_type")
        timeframe = row.get("source_timeframe")
        refs = row.get("source_refs") or ()
        anchors = row.get("price_anchor_refs") or ()
        fact_ref = row.get("fact_ref") or ""
        if (row.get("scope") != "DATED_TECHNICAL_ONLY" or row.get("current_price_qualified") is not False
                or row.get("security_basis") != f"KR:{ticker}" or row.get("currency") != "KRW"
                or row.get("adjustment_basis") != "provider_adjusted_price_v1"
                or row.get("chart_basis_session") != chart_session
                or datetime.fromisoformat(row.get("as_of", "")) != origin
                or semantic not in _VISIBLE_SR_LABELS or timeframe not in _TIMEFRAME_LABELS
                or type(completed.get(timeframe)) is not int or completed[timeframe] <= 0
                or not fact_ref.startswith("v3-zone:") or fact_ref in ids
                or not anchors or not set(anchors) <= set(refs)
                or any(not ref.startswith(("v3-pivot:", "v3-balance-box:")) for ref in anchors)):
            raise ValueError("sr_no_send_dated_binding_unqualified")
        low, high = _number(row.get("raw_low")), _number(row.get("raw_high"))
        role = "SUPPORT" if semantic.endswith("_SUPPORT") else "RESISTANCE"
        if low > high or (role == "SUPPORT" and high >= anchor) or (role == "RESISTANCE" and low <= anchor):
            raise ValueError("sr_no_send_dated_bound_role_mismatch")
        expected_display = format_technical_price_zone(low, high, currency="KRW", current_price=anchor, role=role)
        if row["display"] != expected_display:
            raise ValueError("sr_no_send_dated_display_not_bound_to_raw")
        expected.append(f"• {_VISIBLE_SR_LABELS[semantic]}: {expected_display} · {_TIMEFRAME_LABELS[timeframe]}")
        ids.append(fact_ref)
    rendered = PriceStructureRender(section, tuple(bindings), None, tuple(ids))
    if not ids or section != "\n".join(expected) or validate_price_structure_render(rendered).status != "PASS":
        raise ValueError("sr_no_send_dated_render_invalid")
    return expected[0]


def compose_dated_reference(original, *, ticker, chart_session, origin_at, basis_close,
                            completed, section, bindings, embedded_research=False):
    _original(original, ticker, embedded_research=embedded_research)
    header = _dated_section(ticker=ticker, chart_session=chart_session, origin_at=origin_at,
        basis_close=basis_close, completed=completed, section=section, bindings=bindings)
    count = original.count(header)
    if embedded_research:
        if count != 1 or f"\n## 가격 구조\n\n{section}\n\n" not in original:
            raise ValueError("sr_no_send_embedded_reference_not_exact")
        return _checked(original)
    if (count or "차트 기준 참고 지지/저항" in original
            or original.splitlines().count("진입 시점: UNRESOLVED") != 1):
        raise ValueError("sr_no_send_dated_timing_or_duplicate")
    prefix, tail = _price_block(original)
    return _checked(prefix + "\n\n" + section + tail)
