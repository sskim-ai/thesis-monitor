"""B2-owned New Buyer and backend timing, with unchanged accepted v1 body rows."""
from typing import Literal

from app.services.detailed_stock_message_service import (
    DetailedStockMessagePlan, DetailedRow, _render_rows, _row, _source_number, detailed_render,
)
from app.services.production_b2_execution import ProductionB2ExecutionAuthorizationV1, ProductionB2ExecutionAuthorizationV2
from app.services.kr_forward_valuation_message import KrForwardMessagePlan, render as render_kr
from app.services.unified_snapshot_contract import ContractModel, digest
from app.services import new_buyer_v2_contract as b2
from app.services import new_buyer_request_owner as canonical


class DetailedStockMessagePlanV2(ContractModel):
    contract: Literal["accepted-detailed-stock-message-v2"] = "accepted-detailed-stock-message-v2"
    base: DetailedStockMessagePlan | KrForwardMessagePlan
    b2_request: dict
    b2_result: dict
    authorization: ProductionB2ExecutionAuthorizationV2 | ProductionB2ExecutionAuthorizationV1
    rows: tuple[DetailedRow, ...]
    acceptance_sha256: str


def _selected_support_row(packet, base, timing, security_id):
    """Keep the accepted tactical selection separate from a V3 structural zone."""
    if base.valuation.security_id != security_id:
        return None
    accepted = base.accepted_calibration
    return selected_support_row(packet, base.source_stock, accepted.entries,
                                accepted.decision.get("tactical_choice"), timing)


def selected_support_row(packet, source, entries, tactical_choice, timing):
    """Render one bound support row from an already accepted timing selection."""
    refs = entries.get("tactical_watch_basis") or []
    if (timing["state"] not in {"WAIT_FOR_ZONE", "FAVORABLE_NOW"}
            or timing["reason"] != "EXACT_SELECTED_ZONE_RELATION"
            or timing["selected"] != tactical_choice
            or entries.get("tactical_watch_status") != "RESOLVED"
            or len(refs) != 1 or refs[0] not in timing["evidence_refs"]):
        return None
    ref = refs[0]
    matches = [row for row in packet.evidence if row.ref_id == ref and row.label == "chart_support_zone"]
    if len(matches) != 1 or not matches[0].source_ref.startswith("stock.fact_catalog."):
        return None
    evidence = matches[0]
    fact_id = evidence.source_ref.removeprefix("stock.fact_catalog.")
    stock = source["packet"]["stocks"][0]
    quote = stock["current_price_context"]
    try:
        fact, node, low_reg, low = _source_number(fact_id, "fields.zone_low", source)
        _, _, high_reg, high = _source_number(fact_id, "fields.zone_high", source)
    except (KeyError, ValueError):
        return None
    currency = {"kr": "KRW", "us": "USD"}[packet.market]
    timeframe = fact["fields"].get("timeframe")
    labels = {"daily": "일봉", "weekly": "주봉", "monthly": "월봉"}
    frame = stock["chart_context"].get("timeframes", {}).get(timeframe, {})
    basis = quote.get("price_basis")
    session = packet.assessment_date
    if (fact["fact_type"] != "chart_support_zone" or fact.get("source") != "deterministic_ohlcv_structure"
            or node.get("ticker") != packet.ticker or not evidence.source_time
            or evidence.source_time.subject_ticker != packet.ticker
            or evidence.source_time.canonical_fact_sha256 != digest(fact)
            or fact["as_of_date"] != evidence.as_of or evidence.as_of != session
            or quote.get("as_of_date") != session or frame.get("as_of_date") != session
            or frame.get("candle", {}).get("close") != quote.get("current_price")
            or source["fresh_run_id"] != source["packet"]["source_time_domains"]["run_id"]
            or timeframe not in labels or frame.get("quality") != "available"
            or (basis, frame.get("price_basis")) not in {
                ("adjusted_close", "adjusted"), ("unadjusted_close", "unadjusted"), ("regular_close", "unadjusted")}
            or any(value != currency for value in (fact["fields"].get("currency"), quote.get("currency"),
                entries.get("tactical_currency"), low_reg["unit"], high_reg["unit"]))
            or low != entries.get("tactical_watch_low") or high != entries.get("tactical_watch_high")
            or not 0 < low <= high):
        return None
    from app.services.price_structure_v3_renderer_service import _price_display

    basis_label = "조정봉" if basis == "adjusted_close" else "비조정봉"
    text = f"진입 관찰 지지 구간({session} {labels[timeframe]}·{basis_label}): " \
           f"{_price_display(low, currency)}–{_price_display(high, currency)}"
    return _row("price", "accepted-tactical-support", text, facts=(ref,),
        hashes=(digest(fact), digest(node), digest(low_reg), digest(high_reg)),
        numeric=(fact_id + ":fields.zone_low", fact_id + ":fields.zone_high"),
        formatting="accepted-tactical-support-registry-v1")


def build_detailed_plan_v2(*, packet, base, b2_request, b2_result, authorization):
    presentation = base
    if isinstance(base, KrForwardMessagePlan):
        render_kr(packet, base)
        base = base.base
    if not isinstance(base, DetailedStockMessagePlan):
        raise ValueError("detailed_v2_complete_business_owner_required")
    detailed_render(packet, base)
    payload = canonical.provider_payload(b2_request, expected_request_sha256=authorization.request_sha256)
    context = payload["input"]
    if (authorization.generation_id != base.execution_generation_id
            or authorization.source_generation_id != base.source_generation_id
            or context["source_generation"] != base.source_generation_id
            or context["ticker"] != base.ticker or authorization.ticker != base.ticker
            or context["security_id"] != authorization.security_id
            or authorization.core_sha256 != digest(base.core)
            or authorization.pass_a_sha256 != digest(base.pass_a)
            or authorization.pass_b_sha256 != digest(base.accepted_calibration.decision)
            or digest(context["authority_digests"]) != authorization.authority_sha256):
        raise ValueError("detailed_v2_current_authority_mismatch")
    if (b2_result.get("contract") != "production-b2-accepted-result-v1"
            or b2_result.get("generation_id") != base.execution_generation_id
            or b2_result.get("ticker") != base.ticker
            or b2_result.get("security_id") != authorization.security_id
            or b2_result.get("authorization_sha256") != digest(authorization.model_dump(mode="json"))
            or b2_result.get("request_sha256") != authorization.request_sha256
            or b2_result.get("output_sha256") != digest(b2_result.get("output"))
            or b2_result.get("status") != "PASS"):
        raise ValueError("detailed_v2_accepted_b2_required")
    verdict = canonical.validate_result(b2_result["output"], b2_request,
        expected_request_sha256=authorization.request_sha256)
    if verdict["status"] != "PASS":
        raise ValueError("detailed_v2_semantic_reject")
    output = b2_result["output"]["new_buyer_shadow"]
    axes = b2.presentation_plan(output, context)
    decision = base.accepted_calibration.decision
    score = decision["directional_buy_score"]
    text = "\n".join([
        "AI 분석 판단: " + decision["overall_direction"],
        f"판단 균형: BUY {score:.1f} : SELL {10-score:.1f}",
        "판단 확신도: " + {"HIGH": "높음", "MEDIUM": "중간", "LOW": "낮음"}[decision["confidence"]],
        "신규 매수자: " + axes["fundamental_attractiveness"],
        "진입 시점: " + axes["entry_timing"]["state"],
        "보유자: " + {"HOLDABLE": "HOLD", "REVIEW": "REVIEW", "REDUCE": "REDUCE"}[decision["holder"]],
        decision["holder_reason"],
    ])
    row = _row("judgment", "axes-v2", text,
        facts=tuple(sorted(set(output["reason_evidence_refs"] + output["active_risk_refs"]))),
        hashes=(base.acceptance_sha256, digest(b2_result), digest(authorization.model_dump(mode="json"))),
        formatting="accepted-independent-b2-axes-v2")
    rows = (row, *(r for r in presentation.rows if r.section != "judgment"))
    support = _selected_support_row(packet, base, axes["entry_timing"], authorization.security_id)
    if support is not None:
        rows += (support,)
    binding = dict(base=presentation.acceptance_sha256, request=digest(b2_request), result=digest(b2_result),
        authorization=digest(authorization.model_dump(mode="json")), rows=[r.model_dump(mode="json") for r in rows])
    return DetailedStockMessagePlanV2(base=presentation, b2_request=b2_request, b2_result=b2_result,
        authorization=authorization, rows=rows, acceptance_sha256=digest(binding))


def render_detailed_v2(packet, plan):
    expected = build_detailed_plan_v2(packet=packet, base=plan.base, b2_request=plan.b2_request,
        b2_result=plan.b2_result, authorization=plan.authorization)
    if expected != plan:
        raise ValueError("detailed_v2_plan_changed")
    text = _render_rows(packet, plan.rows)
    forbidden = {"기존 등록 가격 규칙", "데이터 주의", "다음 확인", "미확인"}
    if any(line.strip() in forbidden for line in text.splitlines()):
        raise ValueError("detailed_v2_removed_heading")
    base = plan.base.base if isinstance(plan.base, KrForwardMessagePlan) else plan.base
    result = {"text": text, "generation_id": base.execution_generation_id,
              "plan_sha256": plan.acceptance_sha256, "content_sha256": digest(text), "status": "PASS"}
    if type(plan.authorization) is ProductionB2ExecutionAuthorizationV2:
        result['NO_SEND'] = True
    return result
