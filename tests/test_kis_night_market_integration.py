"""Synthetic fixed-contract data through the existing MARKET request and render path."""

from copy import deepcopy
from datetime import datetime

import pytest

from app.services.kis_night_rest import (
    KIS_NIGHT_POLICY, KisNightContract, build_kis_observation, build_kis_period_only,
    kis_delivery_expiry, normalize_kis_period,
)
from app.services.monitoring_summary import summary_message, verify_summary_message
from app.services.night_futures_session_mapping_service import map_latest_completed_krx_night_session
from app.services.production_message_renderer import market_message
from app.services.production_monitoring_session import ProductionMonitoringSession
from app.services.unified_snapshot_contract import digest
from scripts import m12ds_r4_r4_market as market_owner
from tests.test_c47_optional_night_market import decision, parts, project, reseal


SESSIONS = {"kr": ("2026-12-02", 16), "us": ("2026-12-01", 8)}
CONTRACTS = {
    "KOSPI200": ("A01612", "KR4A016C0004"),
    "KOSDAQ150": ("A06612", "KR4A066C0003"),
}
SYNTHETIC_CLOSES = {"KOSPI200": (840.05, 813.90), "KOSDAQ150": (1243.00, 1266.00)}


def _official_day(contract):
    return dict(kind="DAY_CLOSE", status="QUALIFIED", source_session="DAY", provider="krx",
        product=contract.product, contract_code=contract.code, isin=contract.isin, date="2026-12-01",
        source_ref="synthetic-official-day:" + contract.product, source_sha256=digest("day:" + contract.product),
        received_at="2026-12-01T18:00:00+09:00", evidence="SYNTHETIC", price=100,
        raw=dict(ISU_CD=contract.isin, MKT_NM="정규", BAS_DD="20261201", TDD_CLSPRC="100"))


def observations(cutoff, products, with_day, *, kis_only, no_prior, period_products):
    session = map_latest_completed_krx_night_session(cutoff)
    result, period_only = [], {}
    for product in (*products, *period_products):
        code, isin = CONTRACTS[product]
        contract = KisNightContract(product, code, isin, "202612", kis_delivery_expiry("202612"),
            None)
        raw = dict(stck_bsop_date="20261201", futs_oprc="100", futs_hgpr="102.0",
            futs_lwpr="99", futs_prpr="101.5", acml_vol="500")
        if kis_only:
            close, prior = SYNTHETIC_CLOSES[product]
            raw = daily_bar("20261201", close)
        payload = dict(rt_cd="0", output1=dict(futs_shrn_iscd=code), output2=[raw])
        stamp = datetime.fromisoformat("2026-12-02T07:35:00+09:00")
        periods = {}
        for period in (("W", "M") if product in period_products else ("D", "W", "M")):
            period_payload = (dict(payload, output2=[raw, daily_bar("20261130", prior)])
                if kis_only and period == "D" and product not in no_prior else payload)
            periods[period] = normalize_kis_period(period_payload, contract=contract,
                period=period, session=session, sent_at=stamp, received_at=stamp, cutoff=cutoff,
                source_sha256=digest([product, period, period_payload]), source_ref=f"synthetic:{product}:{period}",
                evidence="SYNTHETIC")
        if product in period_products:
            period_only[product] = build_kis_period_only(contract, session, periods)
        else:
            result.append(build_kis_observation(contract, session, periods,
                day_reference=_official_day(contract) if with_day else None, legacy=not kis_only))
    return result, period_only


def daily_bar(day, close):
    return dict(stck_bsop_date=day, futs_oprc=str(close), futs_hgpr=str(close + 1),
        futs_lwpr=str(close - 1), futs_prpr=str(close), acml_vol="500")


def frozen_market(market, products=tuple(CONTRACTS), with_day=False, *, kis_only=False,
                  no_prior=(), period_products=()):
    packet, seed, graph = parts(market=market)
    source = graph["markets"][market]
    completed, hour = SESSIONS[market]
    now = f"2026-12-02T{hour:02d}:10:00+09:00"
    cutoff = datetime.fromisoformat(now)
    seed["started_at"] = f"2026-12-02T{hour:02d}:00:00+09:00"
    source.update(cutoff=now)
    component = source["component"]
    component.update(session=completed, original_source_time=now)
    if market == "us":
        for row in component["value"]["observations"]:
            row["observed_at"] = completed + "T00:00:00Z"
    component["value_sha256"] = digest(component["value"])
    seed["attempt_hashes"][market] = digest(source)
    packet["market_sources"] = deepcopy(source)
    rows, period_only = observations(cutoff, products, with_day, kis_only=kis_only,
        no_prior=no_prior, period_products=period_products)
    frames = {row['product']: row['night_periods'] for row in rows} | period_only
    admissions = [dict(receipt_path=period["source_ref"], body_path=period["source_ref"] + ".body",
        slot=f"{product}:{key}", raw_sha256=period["source_sha256"], received_at=period["received_at"])
        for product, periods in frames.items() for key, period in periods.items()]
    day = [dict(ref=row["reference_source_record_id"], artifact_sha256=row["reference_source_payload_sha256"])
        for row in rows if row.get("reference_session") == "DAY"]
    value = dict(kis_night_rest=True, observations=rows, coverage={}, admissions=admissions,
        original_krx_receipts=day)
    if kis_only:
        value.update(kis_night_policy=KIS_NIGHT_POLICY, period_only=period_only)
    night = dict(value=value, value_sha256=digest(value), original_run_id=seed["parent_run_id"],
        original_acquisition_id="synthetic-night", observed_at=seed["started_at"],
        source_hashes={**{item["body_path"]:item["raw_sha256"] for item in admissions},
                       **{item["ref"]:item["artifact_sha256"] for item in day}})
    packet["night_and_publication_context"] = graph["night"] = night
    seed["run_acquisitions"]["night"] = night["value_sha256"]
    reseal(packet, seed, graph)
    return packet, seed, graph


def capture_market(tmp_path, market, projected):
    session = ProductionMonitoringSession.__new__(ProductionMonitoringSession)
    session._frozen_cohort = session._manual_source_owner = session._native_owner_parent = None
    session._accepted_batches, session._failed_batches = set(), set()
    session.market, session.gen, session.source_gen = market, "synthetic-run", "synthetic-source"
    session.projected, session.captured, session.requests = {market:projected}, {}, tmp_path
    response = decision(projected["context"])
    response.update(market=market.upper(), night_context_refs=[])
    session.markets, session.fresh_stocks = {market:response}, {}
    request, = session.build("MARKET")
    return request, market_message(session, include_preopen=True)


@pytest.mark.parametrize("market", ("kr", "us"))
@pytest.mark.parametrize("with_day", (False, True))
def test_both_products_reach_real_market_capture_and_message(tmp_path, market, with_day):
    data = frozen_market(market, list(reversed(CONTRACTS)), with_day)
    before = digest(data)
    projected = project(data)
    request, message = capture_market(tmp_path, market, projected)
    context = request["payload"]["input"]
    rows = context["completed_kr_night_context"]["observations"]
    assert [row["series_code"] for row in rows] == ["KRX_KOSPI200_NIGHT_FUT", "KRX_KOSDAQ150_NIGHT_FUT"]
    assert [row["fact_ref"] for row in rows] == ["market:night_futures:1", "market:night_futures:2"]
    for row in rows:
        assert row["fact_ref"] not in context["request_eligible_refs"]
        assert row["period_references"] == {"D":"COMPLETE", "W":"IN_PROGRESS", "M":"IN_PROGRESS"}
        assert row["comparison_verified"] is with_day
        assert row["received_at"] == "2026-12-02T07:35:00+09:00"
        assert row["provider_date"] == "2026-12-01"
    assert "night_context_refs" in request["payload"]["response_schema"]["properties"]
    assert "코스피200" in message["text"] and "코스닥150" in message["text"]
    assert message["text"].count("진행 중 참고") == 4
    marker = "+1.50%" if with_day else "주간장 대비 미산출"
    assert message["text"].count(marker) == 2
    assert digest(data) == before
    assert len(message["completed_kr_night_summary"]) == 2
    summary = summary_message(market=market, generation=message["generation_id"],
        subjects=[], messages=[], omitted={}, completed=SESSIONS[market][0],
        cutoff=data[2]["markets"][market]["cutoff"], market_message=message)
    verify_summary_message(messages=[message, summary], market=market, subjects=[], omitted={})
    assert summary["text"].count(marker) == 2


@pytest.mark.parametrize("product", tuple(CONTRACTS))
def test_partial_market_has_one_registered_level_and_excludes_other(tmp_path, product):
    projected = project(frozen_market("kr", (product,)))
    input_, message = capture_market(tmp_path, "kr", projected)
    assert projected["receipt"]["night_futures_ownership"]["state"] == "PARTIAL_FINAL"
    assert len(input_["payload"]["input"]["completed_kr_night_context"]["observations"]) == 1
    assert message["text"].count("완료 야간 종가") == 1
    assert message["text"].count("최신 완료 야간선물 미확보") == 1


def test_accepted_refs_and_registry_values_remain_independent():
    projected = project(frozen_market("kr", with_day=True))
    ctx = projected["context"]
    response = decision(ctx)
    response.update(market="KR", night_context_refs=["market:night_futures:2"])
    assert market_owner.validate_market(response, ctx)["status"] == "PASS"
    response["night_context_refs"] = ["invented"]
    assert "completed_kr_night_context_ref_mismatch" in market_owner.validate_market(response, ctx)["errors"]
    source = projected["packet"]["market_context"]
    source["night_futures"][0]["value"] += 10
    assert market_owner.numeric_boundary(ctx, source)["status"] == "FAIL"


def test_optional_period_and_day_cannot_inherit_missing_custody(tmp_path):
    packet, seed, graph = frozen_market("kr", ("KOSPI200",), with_day=True)
    night = graph["night"]
    night["source_hashes"].pop("synthetic:KOSPI200:W.body")
    night["source_hashes"].pop("synthetic-official-day:KOSPI200")
    reseal(packet, seed, graph)
    request, message = capture_market(tmp_path, "kr", project((packet, seed, graph)))
    observation, = request["payload"]["input"]["completed_kr_night_context"]["observations"]
    assert observation["period_references"] == {"D":"COMPLETE", "M":"IN_PROGRESS"}
    assert observation["comparison_verified"] is False
    assert "주간장 대비 미산출" in message["text"]


@pytest.mark.parametrize("market", ("kr", "us"))
def test_kis_only_uses_prior_night_for_both_products_and_summary(tmp_path, market):
    packet, seed, graph = frozen_market(market, kis_only=True)
    projected = project((packet, seed, graph))
    request, message = capture_market(tmp_path, market, projected)
    context = request['payload']['input']
    rows = context['completed_kr_night_context']['observations']
    assert [row['reference_session'] for row in rows] == ['NIGHT', 'NIGHT']
    assert [row['reference_date'] for row in rows] == ['2026-12-01', '2026-12-01']
    claims = [item for item in context['numeric_catalog']['claims'] if item['claim_type'] == 'COMPLETED_KR_NIGHT']
    assert {claim['derivation_formula'] for claim in claims} == {'(night_close / same_contract_prior_night_close - 1) * 100'}
    assert {part['observation_date'] for claim in claims for part in claim['components']
        if part['value_role'] == 'BASELINE'} == {'2026-12-01'}
    summary = summary_message(market=market, generation=message['generation_id'], subjects=[], messages=[],
        omitted={}, completed=SESSIONS[market][0], cutoff=graph['markets'][market]['cutoff'], market_message=message)
    verify_summary_message(messages=[message, summary], market=market, subjects=[], omitted={})
    for output in (message, summary):
        assert '840.05pt' in output['text'] and '1,243.00pt' in output['text']
        assert '직전 야간 종가 대비 +3.21%' in output['text']
        assert '직전 야간 종가 대비 -1.82%' in output['text']
        assert '주간장 대비' not in output['text']
    assert all(row['change_pct'] is not None and 'day_change_pct' not in row
        for row in message['completed_kr_night_summary'])
    assert {row['value'] for row in message['preopen_market']
        if row.get('observation_scope') == 'COMPLETED_KR_NIGHT'} == {840.05, 1243.0}


@pytest.mark.parametrize('without_daily', (False, True))
def test_kis_only_partial_periods_are_bound_and_kept_without_daily(tmp_path, without_daily):
    products = () if without_daily else ('KOSPI200',)
    packet, seed, graph = frozen_market('kr', products, kis_only=True,
        no_prior=('KOSPI200',), period_products=('KOSDAQ150',))
    night = graph['night']
    night['source_hashes'].pop('synthetic:KOSDAQ150:W.body')
    reseal(packet, seed, graph)
    projected = project((packet, seed, graph))
    request, message = capture_market(tmp_path, 'kr', projected)
    context = request['payload']['input']
    observed = context['completed_kr_night_context']
    frame, = observed['period_only']
    assert frame['timeframe'] == 'MONTHLY' and frame['status'] == 'PARTIAL_PERIOD'
    assert frame['fact_ref'] not in context['request_eligible_refs']
    assert len(observed['observations']) == len(products)
    assert all(row['reference_session'] is None for row in observed['observations'])
    assert projected['receipt']['night_futures_ownership']['state'] == (
        'PERIOD_REFERENCE_ONLY' if without_daily else 'PARTIAL_FINAL')
    response = decision(projected['context'])
    response.update(market='KR', night_context_refs=[frame['fact_ref']])
    assert market_owner.validate_market(response, projected['context'])['status'] == 'PASS'
    assert '코스닥150 2026년 12월물 · 한투 월봉 1,243.00pt (일부 기간 참고) · 일봉 미확보' in message['text']
    assert '코스닥150 최신 완료 야간선물 미확보' in message['text']
    if products:
        assert '840.05' in message['text'] and '동일 계약 비교 종가 미확보' in message['text']
    assert '주간장 대비' not in message['text']


def test_kis_only_wrong_previous_reference_digest_preserves_level(tmp_path):
    packet, seed, graph = frozen_market('kr', ('KOSPI200',), kis_only=True)
    night = graph['night']
    night['value']['observations'][0]['reference_night_proof']['source_sha256'] = 'f' * 64
    night['value_sha256'] = seed['run_acquisitions']['night'] = digest(night['value'])
    reseal(packet, seed, graph)
    request, message = capture_market(tmp_path, 'kr', project((packet, seed, graph)))
    refs = request['payload']['input']['completed_kr_night_context']['observations']
    assert not refs[0]['comparison_verified']
    assert '840.05' in message['text'] and '동일 계약 비교 종가 미확보' in message['text']
