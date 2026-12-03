"""Opt-in valuation entrypoint: static routing before ephemeral authority.

The backend callback supplies existing genuine capabilities, not JSON approval.
This entrypoint neither loads credentials nor changes the original Parent cap.
"""
import json
import math
import re

import httpx

from app.providers.kiwoom_rest_client import KiwoomRestClient, KiwoomRestError
from app.services.bounded_financial_acquisition import SystemicStop
from app.services.canonical_source_plan import kiwoom_request
from app.services.kiwoom_global_lane import GlobalKiwoomLane, GlobalLaneStop
from app.services.provider_native_valuation_acquisition import (
    add_slots, collect_kr_research_ratios, require_research_listing, routing_markets,
)
from app.services.provider_native_valuation_snapshot import _name, derive_provider_snapshots
from app.services.public_capture_storage import FileCaptureArchive
from app.services.retained_identity_routing import retained_listing_rows
from app.services.vnext_legacy_reuse import descriptor, native_valuation_inputs
from app.services.vnext_public_capture import PublicTransport, safe_error
from app.services.registered_valuation_source_parent import compile_plan, issue_parent
from app.services.registered_valuation_source_intent import require_intent
from app.services.vnext_research_store import digest, encoded, now


def prepare_registered_valuation(*, routing_root, identities, generation_id,
        cutoff, code_sha, provider_config_sha256, acquire_current_context=None, enabled=False):
    if enabled is not True:
        raise ValueError('valuation_preflight_explicit_enable_required')
    rows=retained_listing_rows(routing_root)
    wire=compile_plan(identities=identities,listing_rows=rows,generation_id=generation_id,
        cutoff=cutoff,code_sha=code_sha,provider_config_sha256=provider_config_sha256)
    plan=wire['request_plan']
    receipt=dict(contract='valuation-prewire-static-v1',plan_sha256=plan.plan_sha256,
        identity_sha256=digest(identities),routing_rows_sha256=digest(rows),
        planned_attempts=sum(d.max_transport_attempts for d in plan.descriptors),
        maximum_attempts=19,source_use=False,economic_use=False,model=False,send=False)
    if acquire_current_context is None:
        return dict(status='PREFLIGHT_PASS_LIVE_SCOPE_NOT_ISSUED',receipt=receipt,wire=wire,parent=None)
    if not callable(acquire_current_context):
        raise ValueError('valuation_backend_context_callback_required')
    context=acquire_current_context()
    current=require_intent(context['intent'],generation_id=context['intent_generation'],
        provider='kiwoom',subjects=tuple(identities))
    if current!=identities:
        raise ValueError('valuation_preflight_current_identity_changed')
    parent,actual=issue_parent(intent=context['intent'],intent_generation=context['intent_generation'],
        subjects=tuple(identities),listing_rows=rows,session=context['session'],generation_id=generation_id,
        cutoff=cutoff,code_sha=code_sha,provider_config_sha256=provider_config_sha256,enabled=True)
    if actual['request_plan'].plan_sha256!=plan.plan_sha256:
        raise ValueError('valuation_preflight_plan_changed')
    return dict(status='ORIGINAL_PARENT_ISSUED_SOURCE_ONLY',receipt=receipt,wire=actual,parent=parent)


def prepare_on_demand_research(*, security, approved_subjects, purpose,
                               maximum_physical, retries, no_operations, enabled=False):
    """Freeze one explicit KR research read without issuing a registered intent."""
    ticker = security.get("ticker")
    if (enabled is not True or purpose != "RESEARCH_ONLY" or type(maximum_physical) is not int
            or maximum_physical != 7 or type(retries) is not int or retries != 0
            or no_operations is not True or tuple(approved_subjects or ()) != (ticker,)):
        raise ValueError("research_single_subject_scope_required")
    exchange = security.get("exchange")
    if (not re.fullmatch(r"[0-9]{6}", ticker or "") or security.get("country") != "KR"
            or exchange not in {"KOSDAQ", "KOSPI"}
            or security.get("canonical_security_id") != f"{exchange}:{ticker}"
            or not re.fullmatch(r"[0-9]{8}", security.get("corp_code") or "")
            or not isinstance(security.get("company_name"), str) or not _name(security["company_name"])
            or not re.fullmatch(r"[a-f0-9]{64}", security.get("dart_profile_raw_sha256") or "")):
        raise ValueError("research_exact_kr_issuer_required")
    market = routing_markets({ticker: security}, listing_rows=[])[ticker]
    operations = {"": 1}
    requests = [descriptor(httpx.Request("POST", "https://api.kiwoom.com/oauth2/token"))]

    def kiwoom(key, role, region, subject, api, route, body, *, pages=1, **unused):
        operations[api] = pages
        requests.append(descriptor(kiwoom_request(api, route, body)))

    add_slots(identities={ticker: security}, market_types={ticker: market}, add=None, kiwoom=kiwoom)
    if sum(operations.values()) != maximum_physical:
        raise ValueError("research_request_budget_changed")
    return dict(route="ON_DEMAND_RESEARCH_ONLY", purpose=purpose, security=dict(security),
                market_type=market, retries=retries, delivery="NO_SEND",
                transport=dict(limits={"Kiwoom": maximum_physical}, allow_pagination=True,
                               requests=requests, operation_limits={"Kiwoom": operations}))


def replay_on_demand_research(archive, run_id, *, cutoff=None):
    """Use the original receipts and expose only research display fields."""
    security, = archive.identities()
    market = routing_markets({security["ticker"]: security}, listing_rows=[])[security["ticker"]]
    inputs = native_valuation_inputs(archive, run_id, security, "kiwoom",
                                     market_type=market, cutoff=cutoff)
    verified = [require_research_listing(json.loads(page["raw"]), security=security, market=market)
                for page in inputs["identity_inputs"]["list_pages"]]
    if not verified or verified[-1] is not True or any(verified[:-1]):
        raise ValueError("research_listing_identity_mismatch")
    snapshots = derive_provider_snapshots(inputs, security=security, run_id=run_id)
    body = json.loads(inputs["raw"])
    metrics = []
    for snapshot in snapshots:
        if snapshot.state == "UNAVAILABLE_SECURITY_IDENTITY":
            raise ValueError("research_detail_identity_mismatch")
        item = snapshot.model_dump(mode="json", exclude={
            "new_buyer_valuation_context_eligible", "holder_valuation_context_eligible",
        })
        raw_field = body.get(snapshot.provider_field)
        if (not isinstance(raw_field, (str, int, float, bool))
                or isinstance(raw_field, float) and not math.isfinite(raw_field)):
            raw_field = None
        item["native_snapshot_sha256"] = item.pop("snapshot_sha256")
        item.update(raw_field=raw_field, raw_field_present=snapshot.provider_field in body)
        metrics.append(item)
    return dict(
        status=("RESEARCH_PER_PBR_CAPTURE_PASS" if any(m["display_eligible"] for m in metrics)
                else "RESEARCH_PER_PBR_PROVIDER_UNAVAILABLE"),
        scope="RESEARCH_ONLY", delivery="NO_SEND", active=False, production_eligible=False,
        current_price_qualified=False, direction_allowed=False, security=security, metrics=metrics,
        listing_receipts=[page["receipt"] for page in inputs["identity_inputs"]["list_pages"]],
        detail_receipt=inputs["receipt"],
    )


async def capture_on_demand_research(root, *, run_id, security, settings, code_pins,
                                     approved_subjects, purpose, maximum_physical, retries,
                                     no_operations, enabled=False, inner=None, lane=None,
                                     lane_start_sequence=None):
    plan = prepare_on_demand_research(
        security=security, approved_subjects=approved_subjects, purpose=purpose,
        maximum_physical=maximum_physical, retries=retries, no_operations=no_operations,
        enabled=enabled,
    )
    if inner is None and (type(lane) is not GlobalKiwoomLane or type(lane_start_sequence) is not int
                          or lane._state()["sequence"] != lane_start_sequence):
        raise ValueError("research_idle_global_lane_required")
    archive = FileCaptureArchive(
        root, run_id=run_id, started_at=now(), securities=[plan["security"]],
        code_pins=code_pins, enabled=True,
    )
    route = plan["transport"]
    transport = PublicTransport(
        archive, run_id, secrets=(settings.kiwoom_app_key, settings.kiwoom_secret_key),
        inner=inner, interval=0 if inner is not None else settings.kiwoom_rest_request_interval_seconds,
        scope_plan=route, ledger_root=root, global_lane=lane, lane_start_sequence=lane_start_sequence,
    )
    client = KiwoomRestClient(
        app_key=settings.kiwoom_app_key, secret_key=settings.kiwoom_secret_key,
        base_url=settings.kiwoom_rest_base_url, timeout_seconds=90, max_retries=0,
        request_interval_seconds=0 if inner is not None else settings.kiwoom_rest_request_interval_seconds,
        transport=transport,
    )
    try:
        await collect_kr_research_ratios(
            client, security=plan["security"], market=plan["market_type"],
            maximum_pages=route["operation_limits"]["Kiwoom"]["ka10099"],
        )
        result = replay_on_demand_research(archive, run_id)
    except (ValueError, KiwoomRestError, httpx.HTTPError, GlobalLaneStop, SystemicStop) as exc:
        reason = safe_error(exc)
        result = dict(status="RESEARCH_PER_PBR_CAPTURE_STOPPED", reason=reason, metrics=[],
                      scope="RESEARCH_ONLY", delivery="NO_SEND", active=False,
                      production_eligible=False, security=security)
    finally:
        transport.finish()
        seal = archive.seal_captures()
    attempts = [row for row in transport.events if row.get("physical_started")]
    result.update(run_id=run_id, maximum_physical=maximum_physical, retries=retries,
                  physical_started=len(attempts), remaining=maximum_physical - len(attempts),
                  http_statuses=[row.get("status") for row in attempts],
                  archive_manifest_sha256=archive.manifest_sha256, capture_seal_sha256=seal)
    FileCaptureArchive._write(archive.path.parent / "result.json", encoded(result))
    return result
