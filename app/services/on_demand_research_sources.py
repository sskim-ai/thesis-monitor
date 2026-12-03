"""Compose existing dated research producers for one detached security."""
import asyncio
from copy import deepcopy
from datetime import date, datetime, timezone
import json
from pathlib import Path
import re
from types import SimpleNamespace

import httpx

from app.services.bounded_financial_acquisition import AcquisitionDenied, make_plan, sec_base
from app.services.bounded_financial_projection import project
from app.services.bounded_financial_stock_owner import reported_comparisons
from app.services.dated_economic_research import consume_research
from app.services.dated_research_model import digest, encoded, research_market_date
from app.services.market_session import NEW_YORK, SEOUL
from app.services.on_demand_research import _cutoff, _venue
from app.services.research_artifact_budget import plain_path
from app.services.stock_chart_saved_research import read_pinned
from app.services.unified_run_artifacts import durable_bytes, durable_json


def _pinned_body(pin):
    path = plain_path(pin["path"])
    if not path.is_file() or not 0 < path.stat().st_size <= 8 * 1024**2:
        raise ValueError("official_body_size_or_path")
    raw = path.read_bytes()
    if digest(raw) != pin["sha256"]:
        raise ValueError("official_body_bytes_changed")
    return raw


def _verify_subject(request, security):
    actual = (security["ticker"], security["country"].lower(), _venue(security["exchange"]))
    if actual != (request["ticker"], request["market"], request["exchange"]):
        raise ValueError("research_official_security_scope_mismatch")


def retained_dart_issuer(request):
    from app.providers.opendart_corp_codes import _parse_corp_code_zip

    source = request["retained_dart_issuer_map"]
    if _cutoff(source["captured_at"]) > _cutoff(request["analysis_as_of"]):
        raise ValueError("opendart_corporate_map_after_cutoff")
    matches = [row for row in _parse_corp_code_zip(_pinned_body(source)) if row.stock_code == request["ticker"]]
    if len(matches) != 1 or matches[0].corp_code != request["expected_issuer"]:
        raise ValueError("opendart_exact_listing_issuer_required")
    return matches[0]


async def capture_dart_identity(request, plan, root, *, api_key, inner=None):
    """Use the original OpenDART profile capture after reusing the approved corporate map."""
    from app.services.company_profile_service import OpenDartCompanyProfileSource
    from app.services.public_capture_storage import FileCaptureArchive
    from app.services.stock_chart_kr_research import _identity_capture
    from app.services.vnext_public_capture import PublicTransport, public_descriptor

    company = retained_dart_issuer(request)
    if not api_key or plan["identity_collection_in_this_run"] != 1:
        raise ValueError("opendart_single_profile_slot_not_configured")
    run_id = plan["run_id"]
    store = FileCaptureArchive(root / "capture", run_id=run_id, started_at=datetime.now(timezone.utc).isoformat(),
                               securities=[{"ticker": request["ticker"]}], code_pins={}, enabled=True)
    origin = "https://opendart.fss.or.kr"
    endpoint = "/api/company.json"
    params = {"corp_code": company.corp_code}
    allowed = public_descriptor(httpx.Request("GET", origin + endpoint, params=params))
    allowed.pop("page")
    transport = PublicTransport(store, run_id, secrets=(api_key,), inner=inner, interval=0,
        scope_plan={"limits": {"OpenDART": 1}, "requests": [allowed], "allow_pagination": False})
    try:
        async with asyncio.timeout(20):
            async with httpx.AsyncClient(transport=transport, timeout=15, follow_redirects=False,
                                         trust_env=False) as client:
                response = await client.get(origin + endpoint, params={**params, "crtfc_key": api_key})
                response.raise_for_status()
        raw, receipt = _identity_capture(store, run_id, endpoint, params, _cutoff(request["analysis_as_of"]))
        profile = OpenDartCompanyProfileSource.project_profile(company, json.loads(raw), ticker=request["ticker"],
                                                               company_name=company.corp_name)
        if profile is None or str(json.loads(raw).get("corp_code")) != company.corp_code:
            raise ValueError("opendart_official_profile_scope_mismatch")
        location = root / "capture/raw" / receipt["raw_sha256"]
        identity = {"path": str(location), "sha256": receipt["raw_sha256"], "captured_at": receipt["captured_at"]}
        official_identity(dict(request, official_identity=identity))
        return identity
    finally:
        transport.finish()
        store.seal_captures()


def official_identity(request):
    pin = request["official_identity"]
    cutoff = _cutoff(request["analysis_as_of"])
    captured_at = _cutoff(pin["captured_at"])
    if captured_at > cutoff:
        raise ValueError("official_identity_after_cutoff")
    raw = _pinned_body(pin)
    ticker = request["ticker"]
    if request["market"] == "kr":
        from app.services.stock_chart_kr_research import _EXCHANGES

        row = json.loads(raw)
        corp = row.get("corp_code") or ""
        exchange = _EXCHANGES.get(row.get("corp_cls"))
        if (row.get("status") != "000" or row.get("stock_code") != ticker or not exchange
                or not re.fullmatch(r"[0-9]{8}", corp) or not row.get("corp_name")
                or request.get("expected_issuer", corp) != corp):
            raise ValueError("opendart_official_listing_or_issuer_mismatch")
        security = dict(ticker=ticker, country="KR", exchange=exchange, canonical_security_id=f"{exchange}:{ticker}",
                        canonical_company_id="DART:" + corp, identity_provider="opendart_company", corp_code=corp,
                        company_name=row.get("stock_name") or row["corp_name"], dart_profile_raw_sha256=pin["sha256"],
                        dart_captured_at=captured_at.isoformat())
        content = dict(name=row["corp_name"], industry_code=row.get("induty_code"))
    else:
        from app.services.official_security_identity_service import parse_sec_cover_page_identity

        cik = pin["cik"]
        filing = pin["filing"]
        accession, document = filing["accessionNumber"], filing["primaryDocument"]
        if (not re.fullmatch(r"[0-9]{10}", cik) or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession)
                or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", document)
                or filing["form"] not in {"10-K", "10-Q", "20-F", "40-F"}
                or date.fromisoformat(filing["filingDate"]).isoformat() > research_market_date(request["analysis_as_of"], "us")):
            raise ValueError("sec_official_cover_scope_invalid")
        identity = parse_sec_cover_page_identity(raw.decode(), ticker=ticker, cik=cik,
            source_url=sec_base({"issuer": cik}, filing) + document, filing_accession=accession,
            filing_date=filing["filingDate"], source_form=filing["form"])
        if (str(identity.cik).zfill(10) != cik or identity.issuer_type != request.get("issuer_type", "domestic_us")):
            raise ValueError("sec_issuer_or_class_mismatch")
        exchange = identity.exchange
        security = dict(ticker=ticker, country="US", exchange=exchange, canonical_security_id=f"{exchange}:{ticker}",
                        canonical_company_id="CIK:" + cik, identity_provider="sec_official_identity", cik=cik,
                        company_name=identity.issuer_name, security_type=identity.security_type,
                        issuer_type=identity.issuer_type)
        content = dict(name=identity.issuer_name, source_form=identity.source_form)
    _verify_subject(request, security)
    context = dict(ticker=ticker, category="business_context", source_ref="official-profile:" + pin["sha256"],
                   source_sha256=pin["sha256"], as_of=captured_at.isoformat(), content=content,
                   interpretation="DATED_OFFICIAL_COMPANY_PROFILE_ONLY")
    return security, context


def _original_financial(plan, acquisition, directory, receipts, cutoff):
    for row in receipts:
        if row["attempt"] != 1 or _cutoff(row["finished_at"]) > cutoff:
            raise ValueError("financial_receipt_after_cutoff_or_retry")
    options = {"field_semantics": True}
    if "6-K" in plan["forms"]:
        from app.services.sec_fpi_statement_basis_owner import POLICY

        options.update(statement_basis_policy=POLICY, basis_execution_generation=plan["run_id"])
    projection = project(plan, acquisition, directory, receipts, **options)
    comparisons, denials = reported_comparisons(plan, projection)
    captured = {row["raw_sha256"]: row["finished_at"] for row in receipts if row["raw_sha256"]}
    fields = [row for row in projection["fields"] if row["context_eligible"]]
    evidence = []
    for fact in comparisons:
        cell = fact["fields"]
        raw, = [row for row in fields if row["source_document_id"] == cell["source_receipt"]
                and row["occurrence_id"] == cell["source_occurrences"][0]]
        sha = raw["raw_artifact_sha256"]
        evidence.append(dict(ref=fact["fact_id"], field="financial." + cell["metric"], status="SOURCE_REFERENCE",
            source_sha=sha, lineage_group=fact["quality_receipt_sha256"],
            data=dict(fields=dict(cell, source_cutoff=plan["cutoff"], capture_as_of=captured[sha]),
                      interpretation_eligible=fact["interpretation_eligible"])))
    return dict(financials=evidence, financial_projection_sha256=digest(encoded(projection)),
                denials=projection["denials"] + denials)


def replay_financial(request):
    original = request["original_financial"]
    plan = read_pinned(original["plan"])
    acquisition = read_pinned(original["acquisition"])
    folder = plain_path(original["directory"])
    _verify_subject(request, plan["security"])
    cutoff = _cutoff(request["analysis_as_of"])
    if _cutoff(plan["cutoff"]) > cutoff or plan["maximum_retries_per_request"] or plan["redirects"]:
        raise ValueError("original_bounded_financial_scope_mismatch")
    files = original["receipts"]
    receipts = [read_pinned({"path": str(folder / name), "sha256": checksum}) for name, checksum in sorted(files.items())
                if re.fullmatch(r"request-[0-9]+-attempt-1\.receipt\.json", name)]
    if not receipts or len(receipts) != len(files):
        raise ValueError("original_financial_receipts_required")
    return _original_financial(plan, acquisition, folder, receipts, cutoff)


def dated_input(request, evidence, preserved=None):
    previous, previous_binding = preserved if preserved else ({}, {})
    cutoff = _cutoff(request["analysis_as_of"])
    financial = evidence.get("financials")
    if financial is None:
        financial = [dict(ref=row["original_ref"], source_ref=row["source_ref"], field=row["field"],
                          status=row["original_status"], source_sha=row["source_sha"], lineage_group=row["lineage_group"],
                          scope=row["source_scope"], allowed_use=row["allowed_use"],
                          data=dict(row["original_quality"], fields=row["original_fields"]))
                     for row in previous.get("financial_observations", [])]
    technical = evidence.get("technical", previous.get("technical", {"evidence": []}))
    sr = evidence.get("sr", previous.get("dated_price_structure"))
    contexts = [*previous.get("business_mechanism", {}).get("source_context", []), *evidence.get("business", [])]
    valuation = [row["original_fact"] for row in previous.get("valuation", [])]
    valuation.extend(evidence.get("valuation", []))
    packet = dict(ticker=request["ticker"], market=request["market"], contract="C22C_EXISTING_SOURCE_DATED_INVESTMENT_INPUT",
                  economic=dict(evidence=financial, as_of=cutoff.isoformat(),
                      original_source_sha256=evidence.get("financial_projection_sha256")
                      or previous.get("input_provenance", {}).get("economic_original_source_sha256")),
                  technical=technical, dated_price_structure=sr,
                  technical_source_sha256=evidence.get("technical_source_sha256")
                  or previous.get("input_provenance", {}).get("technical_source_sha256"))
    packet_sha = digest(encoded(packet))
    view = consume_research(packet, input_sha256=packet_sha, extra_valuation=valuation, public_context=contexts,
                            financial_only_allowed=True)
    if request["market"] != view["market"]:
        raise ValueError("composed_market_mismatch")
    if evidence.get("kr_valuation_capture", {}).get("metrics"):
        from app.services.research_valuation_v2 import apply_research_valuation

        view, _ = apply_research_valuation(view, evidence["kr_valuation_capture"])
        # The attached qualified KIS forecast has its own source and remains outside the PER/PBR policy.
        view["valuation"].extend(row for row in previous.get("valuation", [])
                                 if row["metric"] in {"FY1_EPS", "FORWARD_PE", "FPER"})
    return view, dict(byte_binding_verified=True, original_sha256=packet_sha,
                      research_view_sha256=digest(encoded(view)), prior_binding=previous_binding,
                      source_capture_shas=evidence.get("source_capture_shas", {}))


async def _financial_live(request, plan, root, settings, security, *, inner=None):
    from app.services.public_capture_storage import FileCaptureArchive
    from app.services.vnext_public_capture import PublicTransport, ResearchReader
    from app.services.bounded_financial_acquisition import collect

    cutoff = _cutoff(request["analysis_as_of"])
    generation = plan["run_id"]
    provider = "OpenDART" if request["market"] == "kr" else "SEC"
    market_clock = SEOUL if request["market"] == "kr" else NEW_YORK
    filing = make_plan(security, market=request["market"], cutoff=cutoff.astimezone(market_clock), run_id=generation,
                       all_subjects_fresh=True, exact_financial_owner=request["market"] == "us",
                       maximum_retries_per_request=0)
    if filing["maximum_HTTP_attempts"] != plan["financial_reader_max"]:
        raise ValueError("approved_financial_budget_mismatch")
    store = FileCaptureArchive(root / "financial-capture", run_id=generation,
        started_at=datetime.now(timezone.utc).isoformat(), securities=[security], code_pins={}, enabled=True,
        dart_financial_issuer=filing["issuer"] if provider == "OpenDART" else None)
    target = root / "financial"
    target.mkdir(mode=0o700)
    durable_json(target / "frozen-plan.json", filing, exclusive=True)
    transport = PublicTransport(store, generation, secrets=(settings.opendart_api_key,), interval=1.5, inner=inner)
    reader = ResearchReader(filing, target, api_key=settings.opendart_api_key if request["market"] == "kr" else None,
                            user_agent=settings.sec_user_agent, transport=transport)
    data = {}
    try:
        async with asyncio.timeout(600):
            acquisition = await collect(reader)
        durable_json(target / "acquisition.json", acquisition, exclusive=True)
        data = _original_financial(filing, acquisition, target, reader.receipts, cutoff)
        if provider == "OpenDART":
            current = [r for r in acquisition["selected_filings"] if r["role"] == "current"]
            if len(current) == 1:
                data["financial_selected_business_filing"] = {
                    "receipt_no": current[0]["receipt_no"], "filing_date": current[0]["receipt_date"]}
        if provider == "SEC":
            from app.services.company_profile_service import SecCompanyProfileSource

            for raw_path, receipt_text in store.list_captures(generation, "SEC"):
                captured = json.loads(receipt_text)
                if captured["request"]["path"] != f"/submissions/CIK{security['cik']}.json":
                    continue
                profile = SecCompanyProfileSource.from_submissions(
                    SimpleNamespace(ticker=request["ticker"], company_name=security["company_name"]),
                    json.loads(Path(raw_path).read_bytes()), cik=security["cik"])
                if profile is not None and _cutoff(captured["captured_at"]) <= cutoff:
                    data["business"] = [dict(ticker=request["ticker"], category="business_context",
                        source_ref="sec-submissions:" + captured["raw_sha256"], source_sha256=captured["raw_sha256"],
                        as_of=captured["captured_at"], content=dict(name=profile.legal_name,
                            industry=profile.official_industry_description), interpretation="OFFICIAL_INDUSTRY_PROFILE_ONLY")]
                break
    except (AcquisitionDenied, httpx.HTTPError, TimeoutError) as error:
        from app.services.vnext_public_capture import safe_error

        data = dict(denials=[safe_error(error)])
        if hasattr(reader, "output_state"):
            partial = reader.output_state
            durable_json(target / "partial-acquisition.json", dict(partial, denials=[*partial["denials"], *data["denials"]]),
                         exclusive=True)
    finally:
        transport.finish()
        seal = store.seal_captures()
    assert len(transport.events) <= plan["financial_reader_max"]
    return data, {provider: len(transport.events)}, seal


async def _valuation_live(request, plan, root, settings, security, *, lane):
    if request["market"] == "kr":
        from app.services.valuation_research_preflight import capture_on_demand_research

        result = await capture_on_demand_research(root / "valuation-capture", run_id=plan["run_id"],
            security=security, settings=settings, code_pins={}, approved_subjects=(request["ticker"],),
            purpose="RESEARCH_ONLY", maximum_physical=7, retries=0, no_operations=True, enabled=True,
            lane=lane, lane_start_sequence=request["kiwoom_lane_start_sequence"])
        values = result["metrics"]
        _valuation_cutoff(values, request)
        return dict(valuation=values, kr_valuation_capture=result), {"Kiwoom": result["physical_started"]}, result["capture_seal_sha256"]
    from app.services.provider_native_valuation_acquisition import add_slots
    from app.services.provider_native_valuation_snapshot import derive_forward_snapshot, derive_provider_snapshots
    from app.services.public_capture_storage import FileCaptureArchive
    from app.services.vnext_legacy_reuse import descriptor, native_valuation_inputs, valuation
    from app.services.vnext_public_capture import PublicTransport

    requests = []
    def add(*args, **kwargs):
        requests.append(descriptor(args[-1]))
    add_slots(identities={request["ticker"]: security}, market_types={}, add=add, kiwoom=None)
    if len(requests) != plan["maximum_provider_physical_http"]["Finnhub"]:
        raise ValueError("approved_finnhub_budget_mismatch")
    store = FileCaptureArchive(root / "valuation-capture", run_id=plan["run_id"],
        started_at=datetime.now(timezone.utc).isoformat(), securities=[security], code_pins={}, enabled=True)
    transport = PublicTransport(store, plan["run_id"], secrets=(settings.finnhub_api_key,),
        scope_plan=dict(limits={"Finnhub": len(requests)}, requests=requests, allow_pagination=False))
    try:
        await valuation(store, plan["run_id"], [security], settings, transport, market_types={})
        inputs = native_valuation_inputs(store, plan["run_id"], security, "finnhub",
                                         cutoff=_cutoff(request["analysis_as_of"]))
        values = [*derive_provider_snapshots(inputs, security=security, run_id=plan["run_id"]),
                  derive_forward_snapshot(inputs, security=security, run_id=plan["run_id"])]
        rows = [value.model_dump(mode="json") for value in values]
        _valuation_cutoff(rows, request)
    except (AcquisitionDenied, httpx.HTTPError, ValueError, KeyError):
        rows = []
    finally:
        transport.finish()
        seal = store.seal_captures()
    return dict(valuation=rows), {"Finnhub": len(transport.events)}, seal


async def _dart_business_live(request, root, security, *, transport=None):
    from app.providers.dart_text_fallback import fetch_dart_document_text
    from app.services.dart_public_financial_adapter import select_index_section

    spec = request["business_filing"]
    filing = spec["receipt_no"]
    if date.fromisoformat(spec["filing_date"]).isoformat() > research_market_date(request["analysis_as_of"], "kr"):
        raise ValueError("business_filing_after_cutoff")
    output = root / "business"
    output.mkdir(mode=0o700)
    expected = {}
    attempts = []

    async def before(message):
        is_index = not attempts
        allowed = {"rcpNo": filing} if is_index else expected
        path = "/dsaf001/main.do" if is_index else "/report/viewer.do"
        if (len(attempts) >= 2 or message.method != "GET" or message.url.host != "dart.fss.or.kr"
                or message.url.scheme != "https" or message.url.path != path
                or dict(message.url.params) != allowed or not allowed):
            raise ValueError("dart_approved_business_scope_denied")
        attempts.append(dict(path=path, captured_at=None, sha256=None))
        durable_json(output / f"{len(attempts)}.start.json", attempts[-1], exclusive=True)

    async def after(response):
        entry = attempts[-1]
        raw = await response.aread()
        entry.update(status=response.status_code, captured_at=datetime.now(timezone.utc).isoformat())
        if len(raw) <= 2 * 1024**2:
            entry["sha256"] = digest(raw)
            durable_bytes(output / f"{len(attempts)}.body", raw, exclusive=True)
        durable_json(output / f"{len(attempts)}.receipt.json", entry, exclusive=True)
        if entry["sha256"] is None:
            raise ValueError("dart_business_body_size")

    def select(index):
        expected.update(select_index_section(index, receipt_no=filing, corp_code=security["corp_code"],
                                            section_title="II. 사업의 내용"))
        return expected

    context = []
    try:
        wire = transport or httpx.AsyncHTTPTransport(verify=True, trust_env=False, retries=0)
        async with asyncio.timeout(60):
            async with httpx.AsyncClient(transport=wire, timeout=30, follow_redirects=False, trust_env=False,
                                         event_hooks={"request": [before], "response": [after]}) as client:
                document = await fetch_dart_document_text(client, filing, select_viewer=select)
        if (document and document.source == "viewer" and len(attempts) == 2
                and _cutoff(attempts[-1]["captured_at"]) <= _cutoff(request["analysis_as_of"])):
            body = attempts[-1]
            context.append(dict(ticker=request["ticker"], category="business_context",
                source_ref="dart-business:" + body["sha256"], source_sha256=body["sha256"],
                as_of=spec["filing_date"], retrieved_at=body["captured_at"],
                content=dict(filing=filing, observed_excerpt=document.text[:6000]),
                interpretation="PUBLIC_DART_CHAPTER_EXCERPT_WITH_ORIGINAL_SCOPE"))
    except (ValueError, httpx.HTTPError, TimeoutError):
        pass
    return dict(business=context), {"DART public": len(attempts)}, digest(encoded(attempts))


def _valuation_cutoff(rows, request):
    if any(row.get("retrieval_timestamp") and _cutoff(row["retrieval_timestamp"]) > _cutoff(request["analysis_as_of"])
           for row in rows):
        raise ValueError("valuation_receipt_after_cutoff")


async def _technical_live(request, plan, root, settings, *, lane=None, expected_lane_sequence=None):
    from app.services.dated_multiframe_research import assemble, fetch_wm
    from app.services.dated_technical_research import safe_endpoint
    from app.services.kiwoom_global_lane import GlobalLaneStop
    from app.services.ohlcv_client import OhlcvClient
    from app.services.vnext_public_capture import target_session

    client = OhlcvClient()
    cutoff = _cutoff(request["analysis_as_of"])
    session, _ = target_session(request["market"], cutoff)
    if plan.get("completed_session") and plan["completed_session"] != str(session):
        raise ValueError("approved_completed_session_changed")
    key = settings.ohlcv_api_key or settings.action_api_key
    headers = {"X-API-Key": key} if key else {}
    async with httpx.AsyncClient(base_url=safe_endpoint(settings.ohlcv_base_url), headers=headers,
                                 transport=client.transport, follow_redirects=False, timeout=20, trust_env=False) as http:
        feature = await http.options("/ohlcv")
    cap = plan.get("ohlcv_maximum_physical", 44)
    if (feature.status_code != 200 or feature.json().get("research_budget_protocol") != "simple-research-budget-v1"
            or feature.json().get("physical_max") != 44 or feature.json().get("retry") != 0):
        return {}, None, 1, "SERVICE_BUDGET_PROTOCOL_UNAVAILABLE"
    common = dict(symbol=request["ticker"], market=request["market"], run_id=plan["run_id"])
    observed = datetime.now(timezone.utc)
    daily = root / "daily"
    calls = 1
    lane_before = expected_lane_sequence

    def require_lane_count(physical):
        if lane is not None and lane._state()["sequence"] != lane_before + physical:
            raise ValueError("technical_kiwoom_lane_counter_mismatch")

    try:
        require_lane_count(0)
        calls += 1
        _, first = await client.fetch_dated_daily_research(**common, history_through=session, observed_at=observed,
                                                            output=daily, physical_remaining=cap, count=1000)
        count = first["physical_cumulative_count"]
        instance = first["budget_instance"]
        if type(count) is not int or not 0 <= count <= cap or not instance:
            raise ValueError("technical_physical_cap_unverified")
        require_lane_count(count)
        pid = (first.get("service_identity") or {}).get("pid")
        if lane is not None and (type(pid) is not int or pid <= 0):
            raise ValueError("technical_service_pid_unverified")
        sources = {}
        for frame in ("weekly", "monthly"):
            if count == cap:
                break
            calls += 1
            bars, receipt = await fetch_wm(client, **common, timeframe=frame, observed_at=observed,
                analysis_cutoff=session, output=root / frame, remaining=cap - count)
            after = receipt["physical_cumulative_count"]
            if (type(after) is not int or not count <= after <= cap or receipt["budget_instance"] != instance
                    or lane is not None and receipt.get("service_pid") != pid):
                raise ValueError("technical_physical_cap_unverified")
            require_lane_count(after)
            sources[frame] = (bars, receipt)
            count = after
        combined = assemble(client, daily_root=daily, wm_sources=sources, symbol=request["ticker"],
                            market=request["market"], observed_at=observed, output=root / "technical")
        source_sha = digest((root / "technical/NO_SEND.json").read_bytes())
        technical = combined["model_input_preview"]
        sr = dict(SR=combined["SR"], source_sha256=source_sha, as_of=combined["daily_as_of"],
                  source_observed_at=combined["observed_at"], scope="DATED_TECHNICAL_ONLY", current_price_qualified=False)
        if lane is not None:
            require_lane_count(count)
            durable_json(root / "technical/PHYSICAL_BOUNDARY.json", dict(
                ohlcv_service_http=calls, kiwoom_physical_http=count, kiwoom_lane_before=lane_before,
                kiwoom_lane_after=lane_before + count, budget_instance=instance, service_pid=pid,
                approved_completed_session=str(session)), exclusive=True)
        if datetime.now(timezone.utc) > cutoff:
            return {}, count, calls, "TECHNICAL_OBSERVATION_AFTER_CUTOFF"
        return dict(technical=technical, sr=sr, technical_source_sha256=source_sha), count, calls, "AVAILABLE"
    except (httpx.HTTPError, ValueError, KeyError, TimeoutError, GlobalLaneStop):
        return {}, None, calls if calls > 1 else None, "TECHNICAL_CAP_RECEIPT_OR_EVIDENCE_UNAVAILABLE"


async def run_approved_sources(request, plan, root, material):
    from app.config import get_settings
    from app.services.kiwoom_global_lane import GlobalLaneStop, configured_lane

    security, profile = official_identity(request)
    cutoff = _cutoff(request["analysis_as_of"])
    if datetime.now(timezone.utc) >= cutoff:
        raise ValueError("approved_source_window_closed")
    slots = plan["live_sources"]
    needs_lane = "Kiwoom" in plan["maximum_provider_physical_http"]
    lane = configured_lane() if needs_lane else None
    if needs_lane and (lane is None or type(request.get("kiwoom_lane_start_sequence")) is not int
                       or lane._state()["sequence"] != request["kiwoom_lane_start_sequence"]):
        raise ValueError("research_idle_existing_kiwoom_lane_required")
    settings = get_settings()
    if ("financials" in slots and not (settings.opendart_api_key if request["market"] == "kr" else settings.sec_user_agent)
            or "valuation" in slots and not (settings.kiwoom_app_key and settings.kiwoom_secret_key
                                             if request["market"] == "kr" else settings.finnhub_api_key)):
        raise ValueError("approved_existing_provider_configuration_missing")
    evidence = dict(business=[profile], source_capture_shas={})
    counts = dict(request.get("identity_provider_physical_http", {}))
    status = {}
    technical_calls = 0
    unknown = []
    for slot in ("financials", "business", "valuation", "ohlcv"):
        if slot not in slots:
            continue
        if datetime.now(timezone.utc) >= cutoff:
            status[slot] = "APPROVED_SOURCE_WINDOW_CLOSED"
            continue
        if slot == "ohlcv":
            try:
                expected_sequence = request["kiwoom_lane_start_sequence"] + counts.get("Kiwoom", 0)
                if lane._state()["sequence"] != expected_sequence:
                    raise ValueError("source_kiwoom_lane_counter_mismatch")
                async with asyncio.timeout(120):
                    data, attempts, technical_calls, status[slot] = await _technical_live(
                        request, plan, root, settings, lane=lane, expected_lane_sequence=expected_sequence)
            except (ValueError, TimeoutError, httpx.HTTPError, GlobalLaneStop):
                data, attempts, technical_calls, status[slot] = {}, None, None, "TECHNICAL_CAP_RECEIPT_UNAVAILABLE"
            if attempts is None and (technical_calls is None or technical_calls > 1):
                unknown.append("Kiwoom/OHLCV")
            measured = {"Kiwoom": attempts or 0}
        else:
            if slot == "financials":
                data, measured, seal = await _financial_live(request, plan, root, settings, security)
            elif slot == "business":
                spec = request.get("business_filing") or evidence.get("financial_selected_business_filing")
                if not spec:
                    status[slot] = "NO_ELIGIBLE_SELECTED_DART_FILING"
                    continue
                data, measured, seal = await _dart_business_live(dict(request, business_filing=spec), root, security)
            else:
                async with asyncio.timeout(600):
                    data, measured, seal = await _valuation_live(request, plan, root, settings, security, lane=lane)
            evidence["source_capture_shas"][slot] = seal
            status[slot] = "AVAILABLE" if data.get(slot) else "UNAVAILABLE"
        if "business" in data:
            evidence["business"].extend(data.pop("business"))
        evidence.update(data)
        for provider, count in measured.items():
            counts[provider] = counts.get(provider, 0) + count
            if counts[provider] > plan["maximum_provider_physical_http"][provider]:
                raise ValueError("approved_physical_cap_exceeded")
    bound = dated_input(request, evidence, material)
    receipt = dict(source_status=status, provider_physical_http=counts,
                   ohlcv_service_http=technical_calls, physical_count_unconfirmed=unknown,
                   financial_http=None if unknown else sum(counts.values()), source_captures=evidence["source_capture_shas"])
    durable_json(root / "SOURCE_RECEIPT.json", receipt, exclusive=True)
    return bound, receipt
