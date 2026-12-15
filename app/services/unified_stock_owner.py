"""Pure source-only stock assembly. Not registered in production dispatch.

The stock dictionary is the existing source packet, not a new AI schema.
Input replays use only private in-memory SQLite owners and supplied bytes.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
import json

from app.models.financial import FinancialSnapshot
from app.models.event import Event
from app.services.ai_review_service import (
    _chart_knowledge_routing, _compact_chart_structure, build_source_fact_catalog,
    investment_framework_routing,
)
from app.services.cross_market_decision_engine_service import build_decision_evidence_packet
from app.services.current_price_context_service import select_current_price_context
from app.services.direction_timing_ownership_service import build_owned_evidence_packet, stage_alias_catalogs
from app.services.financial_amount_period_service import AMOUNT_PERIOD_CONTRACT
from app.services.financial_quality_service import build_financial_quality_state
from app.services.financial_freshness_service import evaluate_financial_freshness_records
from app.services.numeric_semantic_registry import build_numeric_registry
from app.services.ohlcv_client import _chart_timeframe_context, _summarize_bars
from app.services.ohlcv_completed_bar_finality_service import (
    BarFinality, assess_completed_bar_finality,
)
from app.services.ohlcv_structure_service import analyze_chart_structure
from app.services.packet_owned_technical_context_service import (
    PacketOwnedTechnicalContext, build_packet_owned_technical_context,
)
from app.services.sec_business_field_quality_service import field_errors
from app.services.unified_local_seed_bridge import local_owner
from app.services.unified_persisted_owner_bridge import persisted_owner
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest
from app.services.unified_source_composition import SourceRole
from app.services.unified_source_policy import UnifiedSourcePolicy
from app.services.unified_stock_acquisition import ROLES, StockPlan, decode_owned_role
from app.services.unified_stock_anomaly_scope import (
    ConsumerRows, assess_consumer, materialize_source_components, role_consumers,
)
from app.services.unified_stock_event_input import BoundNewsInput, replay_news


CONTRACT = "unified-complete-stock-owner-v1"
FORBIDDEN = frozenset({"previous_assessment", "deterministic_assessment", "monitoring_state",
    "rendered_message", "rendered_prose", "model_output", "ai_verdict", "overall_direction",
    "directional_balance", "accepted_decision_id", "thesisassessment", "notificationdelivery",
    "prior_accepted", "latest_assessment", "runtime_specificity_plan", "industry_reasoning_plan",
    "state_grounding_requirements", "buy_drivers", "sell_drivers", "balance_summary",
    "archetype_rationale", "tier_rationale", "decisive_reason", "holder_axis", "new_buyer_axis",
    "overall_axis", "model_summary", "model_recommendation", "accepted_plan",
    "frozen_pass_a_classification", "previous_decision", "ai_entry_recommendation",
    "buy_sell_balance", "overall_maturity", "driver_maturity", "model_scores", "model_score",
    "ai_score", "decision_label", "recommendation"})


def reject_downstream(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if key.lower() in FORBIDDEN or key.lower().startswith(("ai_verdict", "model_recommendation")):
                raise ValueError("downstream_output_forbidden:" + key)
            reject_downstream(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            reject_downstream(child)
    elif isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            decoded = json.loads(value)
        except ValueError:
            return
        reject_downstream(decoded)


def _exact(document, expected):
    if digest(document) != expected:
        raise ValueError("frozen_input_hash_mismatch")
    reject_downstream(document)


def _local(document, *, market, session_key, cutoff, ticker, policy, cycle_owner=None, prospective_owner=None):
    from app.services.exact_research_admission import SEED, data, seed_identity
    if document['contract'] == SEED:
        original, _ = data(prospective_owner, policy=policy)
        security = seed_identity(document)
        if (cycle_owner is not None or document != original or document['market'] != market
                or document['session'] != session_key or datetime.fromisoformat(document['cutoff']) != cutoff
                or security['ticker'] != ticker):
            raise ValueError('exact_research_stock_local_seed_binding_changed')
        return {'securitymaster': security}
    for role in document["roles"]:
        projection = local_owner(role=role, market=market, session_key=session_key,
            policy=policy, cycle_owner=cycle_owner, prospective_owner=prospective_owner).project_and_validate(json.dumps(document).encode(), cutoff)
        if not projection.eligible:
            raise ValueError("mandatory_local_seed_ineligible:" + role)
    tables = {}
    for component in document["roles"].values():
        for record in component["records"]:
            if record["record"].get("ticker") == ticker:
                if record["table"] in tables:
                    raise ValueError("duplicate_subject_local_record")
                tables[record["table"]] = record["record"]
    for table in ("watchlistitem", "securitymaster", "investmentthesis"):
        if table not in tables:
            raise ValueError("mandatory_local_record_missing:" + table)
    return tables


def _financial(document, *, ticker, market, cutoff, policy):
    role = SourceRole.model_validate(document["role"])
    if role.symbol != ticker or role.market != market:
        raise ValueError("financial_subject_mismatch")
    replay = persisted_owner(role=role, family=document["family"], policy=policy).project_and_validate(
        json.dumps(document).encode(), cutoff)
    selected = replay.value if replay.eligible else []
    original = document["projection"]
    if digest(original["values"]) != original["normalized_sha256"]:
        raise ValueError("financial_projection_value_hash_mismatch")
    records = {r["record_id"]: r["record"] for r in original["records"]
        if r["table"] == "financialsnapshot"}
    # Reuse the exact detached-copy revalidation used by the Class-C selector.
    # Stored historical quality annotations are not the selected owner's verdict.
    _, _, validated = evaluate_financial_freshness_records(
        [Event.model_validate(r["record"]) for r in original["records"] if r["table"] == "event"],
        [FinancialSnapshot.model_validate(r) for r in records.values()], as_of=cutoff.date())
    validated_by_id = {str(r.id): r for r in validated}
    # Only reported revenue/operating income have direct fact-catalog owners.
    # No new margin, growth, per-share or valuation formula is introduced.
    fields, sources, bindings = {}, {}, {}
    selected_rows = []
    for item in selected:
        if item["metric"] not in {"revenue", "operating_income"}:
            continue
        raw = records[item["record_id"]]
        if raw["ticker"] != ticker or digest(raw) != item["record_sha256"]:
            raise ValueError("financial_record_binding_mismatch")
        row = validated_by_id[item["record_id"]]
        logical = "latest_" + item["metric"]
        metadata = {"period": item["period_end"], "period_type": row.period_type,
            "source_type": row.snapshot_type, "provider": row.provider,
            "filing_date": item["filing_date"], "hard_errors": field_errors(row, logical),
            "soft_outliers": json.loads(row.financial_soft_outliers),
            "fiscal_year": row.fiscal_year, "period_scope": row.period_scope, "is_cumulative": row.is_cumulative,
            "financial_statement_basis_warning": row.financial_statement_basis_warning,
            "period_mapping_validation_failed": row.period_mapping_validation_failed,
            "margin_quality_review": row.margin_quality_review,
            "lineage_verified": True}
        if row.provider == "opendart":
            metadata.update(item["lineage"])
        fields[logical] = item["value"]
        sources[logical] = [metadata]
        bindings[logical] = item
        selected_rows.append(row)
    if not fields:
        return {}, {}, {"status": "UNAVAILABLE", "denials": original["denials"],
            "owner": "project_reported_financial", "version": original["version"]}
    tuples = {(r.financial_period_end, r.currency, r.period_type, r.provider,
               r.source_filing_id) for r in selected_rows}
    if len(tuples) != 1:
        raise ValueError("financial_selected_tuple_mismatch")
    row = selected_rows[0]
    metadata = {**next(iter(sources.values()))[0], "direct_field_sources": sources,
                "financial_amount_period_contract": AMOUNT_PERIOD_CONTRACT}
    valuation = {**fields, "financial_currency": row.currency,
        "latest_earnings_period": str(row.financial_period_end),
        "latest_earnings_period_type": row.period_type,
        "latest_earnings_fiscal_year": row.fiscal_year,
        "latest_earnings_period_scope": row.period_scope,
        "latest_earnings_is_cumulative": row.is_cumulative,
        "earnings_context_is_preliminary": row.snapshot_type == "preliminary_earnings"}
    valuation["financial_quality"] = build_financial_quality_state(valuation, source_metadata=metadata)
    return valuation, bindings, {"status": "SELECTED_OWNER_REPLAYED",
        "owner": "project_reported_financial", "version": original["version"],
        "selected_metrics": sorted(bindings), "denials": original["denials"]}


def _technical(components, roles, *, ticker, market, cutoff, observed_at, native_indicators=None):
    if "completed_close_projection_sha256" in components:
        from app.services.kiwoom_completed_close_owner import historical_only_roles
        roles = historical_only_roles(roles, cutoff=cutoff,
            native_dependency_scope=components.get('native_dependency_scope'),
            market=market, observed_at=observed_at)
    if "completed_session_bar_set" in components:
        from app.services.eligible_completed_session_bars import eligible_completed_roles
        roles, receipt = eligible_completed_roles(roles, ticker=ticker, market=market,
            cutoff=cutoff, observed_at=observed_at)
        if receipt != components["completed_session_bar_set"]:
            raise ValueError("completed_bar_set_receipt_mismatch")
    periods = {}
    for tf in ("daily", "weekly", "monthly"):
        states = {r["date"]: r["bar_state"] for r in components["analysis_view_finality"][tf]["rows"]}
        periods[tf] = [{**r, "bar_state": states[str(r["date"])[:10]]}
            if str(r["date"])[:10] in states else dict(r) for r in roles["adjusted_" + tf]]
    if "native_technical_context" in components:
        from app.services.packet_owned_technical_context_service import (
            build_native_packet_context, unavailable_native_context,
        )
        from app.services.provider_native_technical import build_owned_provider_native_view
        if (native_indicators is None
                or digest(native_indicators) != components["native_indicator_artifacts_sha256"]):
            raise ValueError("native_indicator_component_binding_mismatch")
        view = build_owned_provider_native_view(ticker=ticker, market=market, periods=periods,
            native_indicators=native_indicators, cutoff=cutoff,
            native_dependency_scope=components.get('native_dependency_scope'))
        context = build_native_packet_context(view=view, session="closed", as_of=observed_at)
        if "native_technical_denial" in components:
            context = unavailable_native_context(context, reason=components["native_technical_denial"],
                timeframes=components.get('native_technical_denial_timeframes'))
        if (context.model_dump(mode="json") != components["native_technical_context"]
                or context.technical_context_id != components["technical_context_id"]):
            raise ValueError("native_technical_component_projection_mismatch")
        if "completed_session_bar_set" in components and digest(periods) != components["technical_input_sha256"]:
            raise ValueError("completed_technical_input_mismatch")
        return context, periods
    if native_indicators is not None:
        raise ValueError("native_indicators_require_native_components")
    context = build_packet_owned_technical_context(ticker=ticker, market=market, session="closed",
        as_of=observed_at, periods=periods, cutoff=cutoff, expected_daily_completed=str(cutoff),
        source="sealed_r2b0_kiwoom", source_version="one-shot-stock-source-acquisition-v1")
    if "completed_session_bar_set" in components and digest(periods) != components["technical_input_sha256"]:
        raise ValueError("completed_technical_input_mismatch")
    from app.services.current_effective_technical import project
    historical = components["historical_technical_inventory"]
    if (historical["current_authority"] is not False or historical["context_id"] != context.technical_context_id
            or historical["features_sha256"] != digest(context.features.model_dump(mode="json"))
            or historical["facts"] != {tf: [f.model_dump(mode="json") for f in getattr(context.features, tf).facts] for tf in periods}):
        raise ValueError("historical_technical_inventory_mismatch")
    context = project(context, components["features"])
    if context.technical_context_id != components["technical_context_id"]:
        raise ValueError("technical_component_identity_mismatch")
    for tf in periods:
        if [f.model_dump(mode="json") for f in getattr(context.features, tf).facts] != components["features"][tf]["facts"]:
            raise ValueError("technical_component_fact_parity_mismatch:" + tf)
    return context, periods


def component_binding(components, price_projection=None):
    result = []
    for role, rows in components["role_consumer_matrix"].items():
        for c in rows:
            feature = "owner_dependency" in c
            requirement = "MANDATORY" if c["requirement"] == "MANDATORY_CURRENT_PRICE" else "OPTIONAL"
            if requirement == "MANDATORY" and price_projection is not None:
                eligible = price_projection.availability == "AVAILABLE"
                result.append(dict(role=role, consumer=c["consumer"],
                    packet_path="price_and_positioning.price.current_price", requirement=requirement,
                    Core=False, A=False, B=True, renderer_requires=True, eligible=eligible,
                    selected_value_in_packet=eligible, behavior="INCLUDE" if eligible else "COMPLETED_SESSION_PRICE_UNAVAILABLE",
                    owner=price_projection.contract, projection_sha256=price_projection.projection_sha256,
                    dependency_span=[price_projection.target_session], anomalies=price_projection.target_integrity["issues"]))
                continue
            path = ("technical_context.native_view.periods." + role.removeprefix("adjusted_") + ".indicators"
                if c.get("native_indicators") else
                "technical_context.features." + role.removeprefix("adjusted_") + ".facts:" + c["consumer"]
                if feature else "price_and_positioning.price.current_price" if requirement == "MANDATORY"
                else "chart_context:" + role + ":" + c["consumer"])
            source_only = c["consumer"] in {"v3_long_cycle", "valuation_weekly_close_history"}
            if source_only:
                path = ("valuation" if c["consumer"] == "valuation_weekly_close_history"
                        else "chart_context.structure.price_structure_v3")
            result.append({"role": role, "consumer": c["consumer"], "packet_path": path,
                "requirement": requirement, "Core": False, "A": False, "B": True,
                "renderer_requires": requirement == "MANDATORY", "eligible": c["eligible"],
                "selected_value_in_packet": c["eligible"] and not source_only,
                "behavior": "SOURCE_AVAILABLE_CONSUMER_NOT_MATERIALIZED" if c["eligible"] and source_only
                    else "INCLUDE" if c["eligible"] else
                    "MANDATORY_FIELD_UNAVAILABLE_SOURCE_ANOMALY" if requirement == "MANDATORY" else
                    "UNAVAILABLE_SOURCE_ANOMALY_RELEVANT" if c["reason"] == "SOURCE_ANOMALY_RELEVANT_TO_CONSUMER"
                    else "UNAVAILABLE_" + c["reason"],
                "owner": c["owner"], "dependency_span": c["dependency_span"], "anomalies": c["anomalies"]})
    return result


def assemble_stock(*, plan: StockPlan, ticker: str, receipts: dict, artifacts: dict[str, bytes],
                   local_seed: dict, financial: dict | None, components: dict,
                   expected_hashes: dict, policy: UnifiedSourcePolicy,
                   event_source: BoundNewsInput | None = None,
                   business_cutoff: datetime | None = None,
                   financial_tuple_denial: bool = False,
                   fresh_financial_pending: bool = False,
                   completed_close_source: dict | None = None,
                   completed_price_source: dict | None = None, cycle_owner=None,
                   prospective_owner=None, execution_purpose=None,
                   kr_stock_chart_v3=False, kr_stock_flow_source=None, us_selected_dated_sr=None,
                   observation_sources=None) -> dict:
    """No path lookup, providers, prior assessments or downstream model output."""
    for key, value in (("local", local_seed), ("financial", financial), ("components", components),
                       ("receipts", receipts), ("plan", plan.model_dump(mode="json"))):
        _exact(value, expected_hashes[key])
    event_binding = None
    if fresh_financial_pending and (financial is not None or event_source is not None):
        raise ValueError('fresh_technical_baseline_must_not_import_financial_or_event_state')
    if (event_source is None) != (business_cutoff is None):
        raise ValueError("event_source_and_business_cutoff_required_together")
    if event_source is not None:
        if business_cutoff.utcoffset() is None or business_cutoff < plan.frozen_at:
            raise ValueError("business_cutoff_before_sealed_price_or_naive")
        _exact(event_source.model_dump(mode="json"), expected_hashes["events"])
        _exact(business_cutoff.isoformat(), expected_hashes["business_cutoff"])
    reads = [r for r in plan.reads if r.subject == ticker]
    if len(reads) != 4 or set(receipts) != set(ROLES):
        raise ValueError("exact_four_subject_roles_required")
    market, session_key = reads[0].market, reads[0].latest_completed_session
    if any((r.market, r.latest_completed_session, r.canonical_security_id) !=
           (market, session_key, reads[0].canonical_security_id) for r in reads):
        raise ValueError("stock_role_session_identity_mismatch")

    def artifact(path, expected):
        raw = artifacts[path]
        if sha256_bytes(raw) != expected:
            raise ValueError("stock_artifact_hash_mismatch")
        return raw

    roles = {r.role: decode_owned_role(plan, r, receipts[r.role], artifact) for r in reads}
    from app.services.unified_stock_acquisition import decode_native_indicators
    native_indicators = {}
    for read in reads:
        if read.role.startswith("adjusted_"):
            native = decode_native_indicators(read, receipts[read.role], artifact)
            if native is not None:
                native_indicators[read.timeframe] = native
    if not native_indicators and "native_technical_context" not in components:
        native_indicators = None
    cutoff = date.fromisoformat(session_key)
    params = dict(ticker=ticker, market=market, cutoff=cutoff, observed_at=plan.frozen_at.isoformat(),
        roles=roles, native_indicators=native_indicators)
    if 'native_dependency_scope' in components:
        params['native_dependency_scope'] = components['native_dependency_scope']
    if cycle_owner is not None:
        from app.services.unified_cycle_owner import require_generation
        require_generation(cycle_owner, plan.run_id)
    if prospective_owner is not None:
        from app.services.exact_research_admission import require_source_generation
        require_source_generation(prospective_owner, plan.run_id, purpose=execution_purpose)
    tables = _local(local_seed, market=market, session_key=session_key, cutoff=plan.frozen_at,
        ticker=ticker, policy=policy, cycle_owner=cycle_owner, prospective_owner=prospective_owner)
    security = tables['securitymaster']
    thesis = tables.get('investmentthesis')
    if security["canonical_security_id"] != reads[0].canonical_security_id:
        raise ValueError("stock_local_security_receipt_mismatch")
    price_projection = None
    price_state = None
    completed_bar_reference = None
    if completed_price_source is not None:
        from app.services.completed_price_state import project_state, require_runtime, materialize_state
        if completed_close_source is not None or not fresh_financial_pending or market != 'us':
            raise ValueError('typed_price_requires_single_fresh_us_source')
        _exact(completed_price_source, expected_hashes['completed_price_source'])
        price_state = require_runtime(project_state(source=completed_price_source, plan=plan,
            read=next(r for r in reads if r.role == 'adjusted_daily'), security=security, artifact_reader=artifact))
        price_projection = price_state.numeric_owner
        if 'completed_bar_reference_price_sha256' in components:
            from app.services.completed_session_current_price import project_completed_price
            daily = next(r for r in reads if r.role == 'adjusted_daily')
            completed_bar_reference = project_completed_price(plan=plan, read=daily,
                receipt=receipts[daily.role], artifact_reader=artifact, security=security, currency='USD')
            if completed_bar_reference.availability == 'AVAILABLE':
                price_projection = completed_bar_reference
        replayed_components = materialize_state(state=price_state, **params,
            completed_bar_reference=completed_bar_reference)
    elif completed_close_source is not None:
        from app.services.kiwoom_completed_close_owner import project, materialize
        if not fresh_financial_pending or market != "us":
            raise ValueError("completed_close_requires_fresh_us_owner")
        _exact(completed_close_source, expected_hashes["completed_close_source"])
        price_projection = project(source=completed_close_source, plan=plan,
            read=next(r for r in reads if r.role == "adjusted_daily"), security=security, artifact_reader=artifact)
        replayed_components = materialize(projection=price_projection, **params)
    else:
        if "completed_close_projection_sha256" in components:
            raise ValueError("completed_close_source_required")
        replayed_components = materialize_source_components(**params,
            completed_session="completed_session_bar_set" in components)
    if digest(replayed_components) != digest(components):
        raise ValueError("sealed_component_replay_mismatch")
    if fresh_financial_pending and price_projection is None:
        if market == 'us' and price_state is None:
            raise ValueError('PLAN_GAP_REQUIRED_OWNER_NOT_REQUESTED')
        if market == 'kr':
            from app.services.completed_session_current_price import project_completed_price
            daily = next(r for r in reads if r.role == "adjusted_daily")
            price_projection = project_completed_price(plan=plan, read=daily, receipt=receipts[daily.role],
                artifact_reader=artifact, security=security, currency="KRW")
    binding = component_binding(components, price_projection)
    if price_state is not None and price_projection is None:
        for row in binding:
            if row['requirement'] == 'MANDATORY':
                row.update(requirement='TYPED_UNAVAILABLE', eligible=False, selected_value_in_packet=False,
                    behavior='COMPLETED_SESSION_PRICE_UNAVAILABLE', owner=price_state.contract,
                    price_state_ref=price_state.receipt_sha256, renderer_requires=False)
    missing = [r["packet_path"] for r in binding if r["requirement"] == "MANDATORY" and not r["eligible"]]
    if event_source is not None:
        if event_source.read.market != market:
            raise ValueError("event_stock_market_mismatch")
        event_binding = replay_news(event_source, security=security, business_cutoff=business_cutoff, policy=policy)
    try:
        if fresh_financial_pending:
            valuation, financial_refs = {}, {}
            financial_state = {'status': 'UNAVAILABLE', 'owner': 'fresh_financial_pending',
                               'run_id': plan.run_id}
        else:
            valuation, financial_refs, financial_state = _financial(financial, ticker=ticker, market=market,
                cutoff=plan.frozen_at, policy=policy)
    except ValueError as exc:
        if (event_source is None and not financial_tuple_denial) or str(exc) != "financial_selected_tuple_mismatch":
            raise
        valuation, financial_refs = {}, {}
        financial_state = {"status": "DENIED", "denials": [str(exc)],
            "owner": "project_reported_financial", "version": financial["projection"]["version"]}
    technical, periods = _technical(components, roles, **{k: params[k]
        for k in ("ticker", "market", "cutoff", "observed_at", "native_indicators")})
    currency = technical.currency
    decision = {"current_price": components["current_price"], "currency": currency,
        "price_as_of": session_key, "price_basis": "adjusted_close"}
    if price_projection is not None:
        decision.update(current_price=price_projection.current_price, currency=price_projection.currency,
                        price_as_of=price_projection.price_as_of, price_basis=price_projection.adjustment_basis)
    elif price_state is not None:
        decision.update(current_price=None, price_as_of=None, price_basis='UNAVAILABLE_COMPLETED_CLOSE')
    # The calendar owner has already labelled this separate analysis view. Keep
    # partial bars in the original periods/V3 input, never in confirmed legacy
    # pivots, ATR, boxes or the timeframe candle that proves those structures.
    structure_periods = {
        tf: [row for row in rows
             if assess_completed_bar_finality(row, cutoff=cutoff).state == BarFinality.FINAL]
        for tf, rows in periods.items()
    }
    # Removing partial rows can move a bounded legacy window farther back.
    # Reassess its real selection against the unchanged source, so malformed
    # holes in that wider span are not hidden by the completed-only view.
    structure_consumers = {}
    for tf, rows in structure_periods.items():
        if not rows:
            continue
        selected = role_consumers(rows, role="adjusted_" + tf, timeframe=tf,
            cutoff=cutoff, market=market, observed_at=plan.frozen_at.isoformat())
        structure_consumers[tf] = {c["consumer"]: assess_consumer(periods[tf],
            timeframe=tf, cutoff=cutoff, consumer=ConsumerRows(
                consumer=c["consumer"], owner=c["owner"], selection=c["selection"],
                dates=c["selected_dates"], fields=frozenset(c["required_fields"]),
                requirement=c["requirement"], dependency_span=c["dependency_span"],
                existing_row_integrity_prerequisite=c["existing_row_integrity_prerequisite"]))
            for c in selected}
    timeframes = {}
    for tf in structure_periods:
        consumers = {c["consumer"]: c for c in components["role_consumer_matrix"]["adjusted_" + tf]}
        # The original bar artifact remains unchanged. Only separately owned,
        # eligible native values populate this temporary chart projection.
        rows = [{k: r[k] for k in ("date", "open", "high", "low", "close", "volume", "value") if k in r}
                for r in structure_periods[tf]]
        if technical.native_view is not None and rows:
            native_period = technical.native_view.periods[tf]
            native_quality = technical.quality[{"daily": "D", "weekly": "W", "monthly": "M"}[tf]]
            if (native_period.status == "AVAILABLE" and native_quality.usable_for_current_reasoning
                    and str(rows[-1]["date"])[:10] == native_period.completed_as_of):
                rows[-1].update({key: value for key, value in native_period.indicators.items()
                    if native_period.indicator_quality[key] == "PROVIDER_NATIVE"})
        if (not rows or not consumers["latest_candle_volume_value"]["eligible"]
                or not structure_consumers[tf]["latest_candle_volume_value"]["eligible"]):
            timeframes[tf] = {"quality": "unavailable"}
            continue
        range_eligible = (consumers["period_range_position"]["eligible"]
            and structure_consumers[tf]["period_range_position"]["eligible"])
        summary = _summarize_bars(len(rows), rows) if range_eligible else _summarize_bars(1, rows[-1:])
        value = _chart_timeframe_context(tf, rows[-1:], summary).model_dump(mode="json")
        value.update(completed_bar_only=True, evaluation_as_of=session_key)
        if not range_eligible:
            value["range_position_pct"] = None
            value["period_return_pct"] = None
        timeframes[tf] = value
    daily = timeframes.get("daily", {})
    if (technical.native_view is None and daily.get("quality") == "available"
            and daily.get("as_of_date") == session_key):
        volume_ratio = next((fact for fact in technical.features.daily.facts
            if fact.semantic == "volume_ratio_20" and fact.ticker == ticker
            and fact.timeframe == "daily" and fact.as_of == session_key
            and fact.input_basis == "adjusted_close" and fact.unit == "ratio"
            and fact.completed_bar_only and isinstance(fact.value, Decimal)
            and fact.value.is_finite()), None)
        if volume_ratio is not None:
            # Reuse the current-effective feature and its existing formula;
            # stripped provider indicator columns do not supply this value.
            daily["volume_ratio_20"] = float(volume_ratio.value)
            daily["indicator_source_semantics"]["volume_ratio_20"] = volume_ratio.formula
    structure_ready = all(c["eligible"] for rows in components["role_consumer_matrix"].values() for c in rows
        if c["consumer"] in {"legacy_local_pivots", "legacy_major_swings_atr", "legacy_boxes"})
    structure_ready = structure_ready and all(c["eligible"]
        for consumers in structure_consumers.values() for c in consumers.values()
        if c["consumer"] in {"legacy_local_pivots", "legacy_major_swings_atr", "legacy_boxes"})
    native_entry = (technical.native_view is not None
                    and technical.native_view.allowed_use == "MONITORING_TECHNICAL")
    structure = analyze_chart_structure(structure_periods, timeframe_contexts=timeframes,
        provider_native=technical.native_view is not None,
        defer_entry_scenarios=native_entry, observation_sources=observation_sources) if structure_ready else {}
    if kr_stock_chart_v3 is not False:
        _exact(kr_stock_chart_v3, expected_hashes["kr_stock_chart_v3"])
        if kr_stock_chart_v3 is not True or market != "kr":
            raise ValueError("kr_stock_chart_v3_scope")
        if "completed_session_bar_set" in components:
            from app.services.kr_dated_structure import from_completed_periods
            from app.services.ohlcv_client import OHLCV_PROVIDER_REQUEST_LIMIT
            try:
                v3 = from_completed_periods(ticker=ticker, cutoff=session_key, periods=periods,
                    observed_at=plan.frozen_at.isoformat(), provider_limit=OHLCV_PROVIDER_REQUEST_LIMIT,
                    include_entry_zones=native_entry)
            except (TypeError, ValueError):
                v3 = {}
            if v3:
                if native_entry and v3.get("v3_entry_proposals"):
                    structure["v3_entry_proposals"] = v3.pop("v3_entry_proposals")
                    structure["v3_entry_basis_close"] = v3.pop("v3_entry_basis_close")
                if v3:
                    structure["price_structure_v3"] = v3
    if us_selected_dated_sr is not None:
        _exact(us_selected_dated_sr, expected_hashes["us_selected_dated_sr"])
        if (market != "us" or plan.contract != "selected-original-stock-plan-v1"
                or us_selected_dated_sr.get("generation") != plan.run_id
                or us_selected_dated_sr.get("session") != session_key):
            raise ValueError("us_sr_only_same_selected_source")
        if us_selected_dated_sr.get("enabled") is True:
            from app.services.ohlcv_client import OHLCV_PROVIDER_REQUEST_LIMIT
            from app.services.sealed_native_bridge import require_complete_stock_window
            from app.services.us_dated_source_sr import attach
            # Same decoded Native source, independent adjusted reference only.
            # The isolated technical/B2 periods above remain unchanged.
            for read in reads:
                if read.role.startswith("adjusted_"):
                    require_complete_stock_window(read, receipts[read.role], roles[read.role])
            try:
                structure = attach(structure, enabled=True, ticker=ticker,
                    security_id=reads[0].canonical_security_id, generation=plan.run_id, cutoff=session_key,
                    observed_at=plan.frozen_at.isoformat(),
                    periods={tf: roles["adjusted_" + tf] for tf in ("daily", "weekly", "monthly")}, receipts=receipts,
                    provider_limit=OHLCV_PROVIDER_REQUEST_LIMIT, include_entry_zones=native_entry)
            except (KeyError, TypeError, ValueError):
                # Optional structure does not change the existing V2 facts.
                pass
    flow = None
    if kr_stock_flow_source is not None:
        from app.services.kr_stock_flow_source import project
        _exact(kr_stock_flow_source, expected_hashes["kr_stock_flow_source"])
        if market != "kr" or "completed_session_bar_set" not in components:
            raise ValueError("kr_stock_flow_requires_owned_completed_daily")
        daily = next(r for r in reads if r.role == "adjusted_daily")
        try:
            flow = project(source=kr_stock_flow_source, plan=plan, daily=daily,
                           completed_daily_rows=periods["daily"])
        except ValueError:
            # A valid optional receipt with no usable target row must not block prices.
            flow = None
    price_and_positioning = {"price": decision, **({"supply": flow} if flow else {})}
    adjusted_reference = completed_bar_reference is not None and completed_bar_reference.availability == 'AVAILABLE'
    isolated_price = (completed_close_source is not None or price_state is not None) and not (
        adjusted_reference and components.get('completed_bar_reference_chart_qualified') is True)
    if native_entry and not isolated_price:
        from app.services.ohlcv_structure_service import project_entry_scenarios
        from app.services.new_buyer_base_contract import number
        proposals = structure.pop("v3_entry_proposals", [])
        v3_close = structure.pop("v3_entry_basis_close", None)
        quote = dict(value=decision.get("current_price"), currency=decision.get("currency"),
                     basis=decision.get("price_basis"), as_of=decision.get("price_as_of"))
        if (quote["basis"] != "adjusted_close" or number(v3_close) is None
                or number(v3_close) != number(quote["value"])):
            proposals = []
        structure = project_entry_scenarios(structure, periods=structure_periods,
            timeframes=timeframes, quote=quote, session=session_key, v3_proposals=proposals,
            observation_sources=observation_sources if structure_ready else None)
        if observation_sources is not None and observation_sources.get("frames"):
            observation_sources.update(ticker=ticker, market=market, native_hash=technical.native_view.source_hash)
    else:
        structure.pop("v3_entry_proposals", None)
        structure.pop("v3_entry_basis_close", None)
    chart = {"available": False if isolated_price else bool(timeframes),
        "quality": "unavailable" if isolated_price else "fresh", "source": "kiwoom",
        "timeframes": timeframes, "structure": _compact_chart_structure(structure) if structure else {},
        "stored_price_rules": json.loads(thesis["price_rules"]) if thesis is not None else {}}
    event_evidence = event_binding["evidence"] if event_binding else []
    at = business_cutoff or plan.frozen_at
    facts = build_source_fact_catalog(assessment_date=at.date(), capital_actions=[], evidence=event_evidence,
        valuation=valuation, price=price_and_positioning, chart=chart, monitoring_state={})
    # Empty auto-generated earnings envelopes are not observed evidence.
    facts = [f for f in facts if f["fact_type"] != "earnings" or financial_refs]
    if price_state is not None and price_projection is None:
        # An attempted-but-unavailable price is not an undated numeric fact.
        # Its exact source decision travels separately in current_price_state.
        facts = [f for f in facts if f['fact_type'] != 'price']
        facts.append(dict(fact_id='price:availability', fact_type='price',
            as_of_date=price_state.observation_time.date().isoformat(),
            source=price_state.contract, fields=dict(availability=price_state.state,
                reason_code=price_state.reason_code, price_state_ref=price_state.receipt_sha256,
                observation_time=price_state.observation_time.isoformat(),
                temporal_scope='SOURCE_ATTEMPT_OBSERVATION_NOT_PRICE_ASOF')))
    company = tables.get("company", {})
    thesis_context = {} if thesis is None else {
        "core_thesis": thesis["core_thesis"], "time_horizon": thesis.get("time_horizon"),
        **{k: json.loads(thesis[k]) for k in ("thesis_drivers", "validation_metrics", "strengthen_signals",
            "weaken_signals", "invalidation_signals", "market_expectations", "valuation_framework", "macro_exposures")}}
    company_name = tables['watchlistitem']['company_name'] if thesis is not None else security['company_name']
    stock = {"ticker": ticker, "company_name": company_name, "thesis_version": thesis['version'] if thesis is not None else None,
        "industry": company.get("industry"), "sector": company.get("sector"),
        "business_model": company.get("business_units"), "revenue_sources": company.get("revenue_sources"),
        "thesis": thesis_context,
        "evidence": event_evidence, "valuation": valuation, "price_and_positioning": price_and_positioning,
        "chart_context": chart, "fact_catalog": facts, "numeric_registry": build_numeric_registry(facts),
        "current_price_context": select_current_price_context({"decision": decision}),
        "technical_context": technical.model_dump(mode="json"),
        "data_cautions": sorted({r["behavior"] + ":" + r["role"] + ":" + r["consumer"]
            for r in binding if not r["eligible"]} | {"OPTIONAL_ESTIMATE_UNAVAILABLE", "OPTIONAL_CF_WC_UNAVAILABLE",
                "QUERY_TIME_SOURCE_NOT_OFFICIAL_REGULAR_CLOSE_AUTHORITY"})}
    if price_state is not None:
        from app.services.completed_price_state import technical_state
        stock['current_price_state'] = price_state.model_dump(mode='json')
        stock['technical_chart_state'] = technical_state(roles, target_session=cutoff,
            completed_bar_reference=completed_bar_reference)
        if price_projection is None:
            stock['current_price_context'].update(contract='current-price-context-v2', availability='UNAVAILABLE',
                reason=price_state.reason_code, current_price=None, as_of_date=None,
                price_basis='UNAVAILABLE_COMPLETED_CLOSE', price_state=price_state.model_dump(mode='json'))
    if completed_close_source is not None or price_state is not None:
        stock["data_cautions"].remove("QUERY_TIME_SOURCE_NOT_OFFICIAL_REGULAR_CLOSE_AUTHORITY")
        stock["data_cautions"].append('PROVIDER_COMPLETED_ADJUSTED_DAILY_REFERENCE_NOT_REALTIME' if adjusted_reference
            else "COMPLETED_REGULAR_SESSION_CLOSE_NOT_REALTIME" if price_projection else 'COMPLETED_CLOSE_UNAVAILABLE')
    if completed_bar_reference is not None:
        stock['completed_bar_reference_price'] = completed_bar_reference.analysis_reference()
        regular = price_state.numeric_owner
        comparable = adjusted_reference and regular is not None
        stock['independent_price_basis_comparison'] = dict(
            classification=('SAME_VALUE_DISTINCT_DECLARED_BASIS' if completed_bar_reference.current_price==regular.current_price
                else 'DIFFERENT_VALUES_DISTINCT_DECLARED_BASIS') if comparable else 'NO_TWO_QUALIFIED_PRICES',
            adjusted_reference_sha256=completed_bar_reference.projection_sha256,
            regular_close_sha256=regular.projection_sha256 if regular else None,
            basis_equivalence_proven=False, corporate_action_conversion='NOT_PROVEN_NOT_INFERRED',
            regular_close_state=price_state.state)
    stock["knowledge_routing"] = investment_framework_routing(stock["industry"], stock["business_model"],
        thesis_context.get('core_thesis', ''), sector=stock["sector"], revenue_sources=stock["revenue_sources"],
        has_earnings=bool(financial_refs), has_price_context=bool(decision["current_price"]),
        preliminary_earnings=bool(valuation.get("earnings_context_is_preliminary")),
        has_adr_basis_risk=security.get("security_type") in {"adr", "gdr"})
    stock["chart_knowledge_routing"] = _chart_knowledge_routing(chart)
    packet = {"packet_id": plan.run_id + ":" + market, "market": market,
        "assessment_date": at.date().isoformat(), "generated_at": at.isoformat(),
        "schema_version": 4, "stocks": [stock]}
    if event_source is not None:
        packet["source_time_domains"] = {"price_source_frozen_at": plan.frozen_at.isoformat(),
            "price_session": session_key, "business_cutoff": business_cutoff.isoformat(),
            "financial_projection_cutoff": financial["projection"]["cutoff"],
            "scope": "MIXED_TIME_MATERIALIZER_PROOF_NOT_HISTORICAL_PRODUCTION_DECISION"}
    # Consume the serialized packet through its real loader. Producer-only
    # Decimal instances must not grant permissions lost at the JSON boundary.
    serialized_technical = PacketOwnedTechnicalContext.model_validate(stock["technical_context"])
    evidence = build_decision_evidence_packet(packet=packet, stock=stock, technical_context=serialized_technical)
    from scripts.m12dk_current_source_authority import earnings_lineage_receipt
    business = [earnings_lineage_receipt(ref.model_dump(mode="json"), stock, packet)
        for ref in evidence.evidence if ref.source_ref and ref.source_ref.startswith("stock.fact_catalog.earnings:")]
    if event_source is not None:
        financial_state = {**financial_state, "earnings_qualification": deepcopy(business)}
        denied = [r for r in business if r["status"] != "PASS"]
        if denied:
            financial_state.update(status="DENIED", denial_reason="existing_earnings_owner_rejected")
            facts[:] = [f for f in facts if f["fact_type"] not in {"earnings", "financial_quality"}]
            stock["valuation"] = {}
            stock["numeric_registry"] = build_numeric_registry(facts)
            evidence = build_decision_evidence_packet(packet=packet, stock=stock, technical_context=serialized_technical)
        if financial_state["status"] in {"DENIED", "UNAVAILABLE"}:
            stock["data_cautions"].append("REPORTED_FINANCIAL_UNAVAILABLE_OR_DENIED_SEE_FINANCIAL_STATE")
        selected = {r["event_fingerprint"]: r for r in event_binding["selected"] if r["status"] == "PASS"}
        for ref in evidence.evidence:
            if not ref.source_ref.startswith("stock.fact_catalog.event:"):
                continue
            fp = ref.source_ref.removeprefix("stock.fact_catalog.event:").split(":", 1)[0]
            if fp not in selected:
                raise ValueError("event_typed_ref_not_selected_by_owner")
            business.append({"status": "PASS", "source_kind": "BUSINESS_EVENT", "ref_id": ref.ref_id,
                "ticker": ticker, "event_fingerprint": fp, "source_receipt_sha256": event_binding["source_receipt_sha256"],
                "raw_sha256": event_binding["raw_sha256"], "event": selected[fp]})
        # Cautions participate in the typed evidence identity too.
        evidence = build_decision_evidence_packet(packet=packet, stock=stock, technical_context=serialized_technical)
    owned = build_owned_evidence_packet(evidence, stock=stock)
    stage_alias_catalogs(owned)
    usable = [r for r in business if r["status"] == "PASS"]
    if not usable:
        missing.append("observed_business_union:eligible_reported_financial_or_event")
    registry_errors = [r for r in stock["numeric_registry"] if not r["registered"]]
    if registry_errors:
        missing.append("numeric_registry:unregistered_fields")
    graph = {f["fact_id"]: {"ticker": ticker, "fact_sha256": digest(f),
        "source": "business_events" if f["fact_id"].startswith("event:") else
            "selected_financial" if f["fact_type"] in {"earnings", "financial_quality"}
            else "local_seed" if f["fact_type"] in {"security_identity", "security_basis", "chart_price_rules"}
            else "sealed_stock_roles",
        "input_sha256": expected_hashes["events"] if f["fact_id"].startswith("event:") else
            expected_hashes["financial"] if f["fact_type"] in {"earnings", "financial_quality"}
            else expected_hashes["local"] if f["fact_type"] in {"security_identity", "security_basis", "chart_price_rules"}
            else expected_hashes["receipts"]} for f in facts}
    for node in graph.values():
        if node["source"] == "business_events":
            node["event_binding"] = deepcopy(event_binding)
        elif node["source"] == "selected_financial":
            node["records"] = deepcopy(financial_refs)
        elif node["source"] == "local_seed":
            node["records"] = {table: {"record_id": str(row["id"]), "record_sha256": digest(row)}
                for table, row in tables.items()}
        else:
            node["roles"] = {role: {"receipt_sha256": digest(receipt),
                "normalized_sha256": receipt["normalized_sha256"],
                "raw_sha256": [page["source_sha256"] for page in receipt["pages"]]}
                for role, receipt in receipts.items()}
            node["component_projection_sha256"] = expected_hashes["components"]
            if price_projection is not None:
                node["completed_price_projection_sha256"] = price_projection.projection_sha256
    if flow is not None:
        node = graph["positioning:" + session_key]
        node.update(source="sealed_kr_stock_flow",
            input_sha256=expected_hashes["kr_stock_flow_source"],
            receipt_sha256=kr_stock_flow_source["receipt_sha256"],
            sealed_receipt_sha256=kr_stock_flow_source["sealed_receipt_sha256"],
            raw_sha256=kr_stock_flow_source["raw_sha256"])
        node.pop("roles")
        node.pop("component_projection_sha256")
        node.pop("completed_price_projection_sha256", None)
    numeric_graph = [{"fact_id": r["fact_id"], "field_path": r["field_path"],
        "registry_entry_sha256": digest(r), "source_node_sha256": digest(graph[r["fact_id"]])}
        for r in stock["numeric_registry"]]
    evidence_graph = {r.ref_id: {"ticker": ticker, "source_ref": r.source_ref,
        "evidence_sha256": digest(r.model_dump(mode="json")),
        "input_hashes": deepcopy(expected_hashes),
        "technical_context_id": technical.technical_context_id}
        for r in evidence.evidence}
    return {"contract": CONTRACT, "ticker": ticker, "market": market,
        "status": "PASS" if not missing else "BLOCKED", "mandatory_missing": missing,
        "packet": packet, "packet_sha256": digest(packet) if not missing else None,
        "diagnostic_packet_sha256": digest(packet), "evidence_packet": evidence.model_dump(mode="json"),
        "ownership": owned.model_dump(mode="json"), "component_binding": binding,
        "source_graph": graph, "financial_bindings": financial_refs, "financial_state": financial_state,
        "numeric_registry_graph": numeric_graph, "evidence_reference_graph": evidence_graph,
        "observed_business_union": business, "observed_business_cardinality": len(usable),
        "numeric_registry_unregistered": registry_errors, "input_hashes": deepcopy(expected_hashes),
        "complete_source_adapter_qualified": False,
        **({"completed_session_current_price": price_projection.model_dump(mode="json")} if price_projection else {}),
        **({'current_price_state': price_state.model_dump(mode='json')} if price_state else {}),
        **({'completed_bar_reference_price': completed_bar_reference.model_dump(mode='json')} if completed_bar_reference else {}),
        **({"event_binding": event_binding, "event_source": event_source.model_dump(mode="json"),
            "business_cutoff": business_cutoff.isoformat(), "event_policy": sorted(policy.allowed_providers)}
           if event_source is not None else {})}


def _validate_kr_flow_binding(result, stock, fact, binding, source):
    """Bind the producer's dedicated positioning fact to its original flow receipt."""
    from app.services.kr_stock_flow_source import BASIS

    fields=fact["fields"]
    if (source is None or result["market"]!="kr" or fact["fact_type"]!="positioning"
            or fields!=stock["price_and_positioning"].get("supply")
            or fact["fact_id"]!="positioning:"+str(fields.get("as_of_date"))
            or source["scope"]!=fields.get("scope") or fields.get("scope")!="KR_INDIVIDUAL_SECURITY"
            or fields.get("basis")!=BASIS or fields.get("unit")!="shares"
            or fields.get("ticker")!=stock["ticker"] or fields.get("source_generation")!=source["run_id"]
            or fields.get("source_role")!=source["read"]["entry_id"]
            or fields.get("as_of_date")!=source["read"]["latest_completed_session"]
            or fields.get("canonical_security_id")!=source["read"]["canonical_security_id"]
            or digest(source)!=result["input_hashes"].get("kr_stock_flow_source")
            or digest(source["receipt"])!=source["receipt_sha256"]
            or any(binding.get(key)!=source[key] for key in
                   ("receipt_sha256","sealed_receipt_sha256","raw_sha256"))):
        raise ValueError("assembled_kr_stock_flow_source_binding_mismatch")


def validate_assembled(result, *, expected_result_sha256, versioned_business_inputs=None,
                       kr_stock_flow_source=None):
    """Detect post-owner mutation without trusting packet or PASS labels."""
    if digest(result) != expected_result_sha256:
        raise ValueError("assembled_result_hash_mismatch")
    stock = result["packet"]["stocks"][0]
    completed_bar_reference = None
    if 'completed_bar_reference_price' in result:
        from app.services.completed_session_current_price import CompletedSessionCurrentPriceProjection
        completed_bar_reference = CompletedSessionCurrentPriceProjection.model_validate(result['completed_bar_reference_price'])
        if (result['market'] != 'us' or completed_bar_reference.ticker != stock['ticker']
                or completed_bar_reference.generation_id != result['current_price_state']['source_generation']
                or completed_bar_reference.canonical_security_id != result['current_price_state']['security_id']
                or completed_bar_reference.target_session != result['current_price_state']['target_session']
                or completed_bar_reference.market != 'us' or completed_bar_reference.currency != 'USD'
                or completed_bar_reference.source_plan_sha256 != result['input_hashes']['plan']
                or stock.get('completed_bar_reference_price') != completed_bar_reference.analysis_reference()):
            raise ValueError('completed_bar_reference_packet_binding_mismatch')
        if (completed_bar_reference.availability == 'AVAILABLE'
                and result.get('completed_session_current_price') != completed_bar_reference.model_dump(mode='json')):
            raise ValueError('completed_bar_reference_not_selected')
    state = None
    if 'current_price_state' in result:
        from app.services.completed_price_state import require_runtime
        state = require_runtime(result['current_price_state'])
        if (state.source_input_sha256 != result['input_hashes'].get('completed_price_source')
                or stock.get('current_price_state') != state.model_dump(mode='json')
                or state.ticker != stock['ticker']):
            raise ValueError('completed_price_state_binding_mismatch')
        if state.numeric_owner is None and not (completed_bar_reference is not None and completed_bar_reference.availability == 'AVAILABLE'):
            context = stock['current_price_context']
            if (context.get('contract') != 'current-price-context-v2' or context.get('current_price') is not None
                    or context.get('price_state') != state.model_dump(mode='json')
                    or result.get('completed_session_current_price') is not None):
                raise ValueError('unavailable_price_packet_binding_mismatch')
    if "completed_session_current_price" in result:
        from app.services.completed_session_current_price import CompletedSessionCurrentPriceProjection
        from app.services.kiwoom_completed_close_owner import KiwoomCompletedClose, CONTRACT as CLOSE_V2
        projection_type = (KiwoomCompletedClose if result["completed_session_current_price"]["contract"] == CLOSE_V2
            else CompletedSessionCurrentPriceProjection)
        price = projection_type.model_validate(result["completed_session_current_price"])
        if projection_type is KiwoomCompletedClose and (
                (state is not None and state.numeric_owner != price) or
                (state is None and price.supplement_source_sha256 != result["input_hashes"].get("completed_close_source"))):
            raise ValueError("completed_close_supplement_binding_mismatch")
        context = stock["current_price_context"]
        decision = stock["price_and_positioning"]["price"]
        if (price.ticker != stock["ticker"] or price.market != result["market"]
                or price.source_plan_sha256 != result["input_hashes"]["plan"]
                or (context["current_price"], context["as_of_date"], context["currency"], context["price_basis"]) !=
                    (price.current_price, price.price_as_of, price.currency, price.adjustment_basis)
                or (decision["current_price"], decision["price_as_of"]) != (price.current_price, price.price_as_of)):
            raise ValueError("completed_price_packet_binding_mismatch")
    versioned = None
    if 'versioned_business' in result['input_hashes']:
        from app.services.versioned_business_stock_owner import replay_version
        if versioned_business_inputs is None:
            raise ValueError('versioned_business_source_replay_required')
        versioned = replay_version(**versioned_business_inputs)
        if (versioned['ticker'] != stock['ticker']
                or versioned['current_cutoff'] != result['packet']['generated_at']
                or versioned['version_sha256'] != result['input_hashes']['versioned_business']
                or [f for f in stock['fact_catalog'] if f.get('fact_type') == 'earnings_comparison'] != versioned['facts']):
            raise ValueError('versioned_business_source_binding_mismatch')
    if "event_source" in result:
        event_source = BoundNewsInput.model_validate(result["event_source"])
        if event_source.read.market != result["market"] or event_source.read.subject != stock["ticker"]:
            raise ValueError("event_stock_market_or_subject_mismatch")
        cutoff = datetime.fromisoformat(result["business_cutoff"])
        if digest(result["event_source"]) != result["input_hashes"]["events"] or digest(cutoff.isoformat()) != result["input_hashes"]["business_cutoff"]:
            raise ValueError("event_input_hash_mismatch")
        replayed = replay_news(event_source, security=event_source.read.security,
            business_cutoff=cutoff, policy=UnifiedSourcePolicy(frozenset(result["event_policy"])))
        if replayed != result["event_binding"] or stock["evidence"] != replayed["evidence"]:
            raise ValueError("event_source_replay_mismatch")
        from app.services.canonical_fact_service import canonical_event_fact
        expected_events = [canonical_event_fact(item) for item in replayed["evidence"]]
        if [f for f in stock["fact_catalog"] if f["fact_id"].startswith("event:")] != expected_events:
            raise ValueError("event_catalog_not_owned_by_source")
        domains = result["packet"].get("source_time_domains", {})
        if domains.get("business_cutoff") != cutoff.isoformat() or result["packet"]["generated_at"] != cutoff.isoformat():
            raise ValueError("business_time_domain_mismatch")
    reject_downstream(stock)
    registry_builder = build_numeric_registry
    if versioned is not None:
        from app.services.bounded_financial_stock_owner import build_shadow_numeric_registry
        registry_builder = build_shadow_numeric_registry
    if stock["ticker"] != result["ticker"] or stock["numeric_registry"] != registry_builder(stock["fact_catalog"]):
        raise ValueError("numeric_registry_or_subject_mismatch")
    if digest(result["packet"]) != result["diagnostic_packet_sha256"]:
        raise ValueError("packet_hash_mismatch")
    if result["status"] == "PASS" and result["packet_sha256"] != digest(result["packet"]):
        raise ValueError("qualified_packet_hash_mismatch")
    technical = PacketOwnedTechnicalContext.model_validate(stock["technical_context"])
    if technical.ticker != stock["ticker"] or technical.market != result["market"]:
        raise ValueError("technical_subject_mismatch")
    evidence = build_decision_evidence_packet(packet=result["packet"], stock=stock, technical_context=technical)
    owned = build_owned_evidence_packet(evidence, stock=stock)
    if evidence.model_dump(mode="json") != result["evidence_packet"] or owned.model_dump(mode="json") != result["ownership"]:
        raise ValueError("typed_evidence_binding_mismatch")
    if set(result["evidence_reference_graph"]) != {r.ref_id for r in evidence.evidence}:
        raise ValueError("evidence_graph_coverage_mismatch")
    for ref in evidence.evidence:
        node = result["evidence_reference_graph"][ref.ref_id]
        if (node["ticker"] != stock["ticker"] or node["source_ref"] != ref.source_ref
                or node["evidence_sha256"] != digest(ref.model_dump(mode="json"))
                or node["input_hashes"] != result["input_hashes"]
                or node["technical_context_id"] != technical.technical_context_id):
            raise ValueError("evidence_reference_mismatch")
    if set(result["source_graph"]) != {f["fact_id"] for f in stock["fact_catalog"]}:
        raise ValueError("source_graph_coverage_mismatch")
    for fact in stock["fact_catalog"]:
        binding = result["source_graph"][fact["fact_id"]]
        if binding["ticker"] != stock["ticker"] or binding["fact_sha256"] != digest(fact):
            raise ValueError("source_reference_mismatch")
        if binding["source"] == "sealed_kr_stock_flow":
            _validate_kr_flow_binding(result, stock, fact, binding, kr_stock_flow_source)
        key = {"selected_financial": "financial", "local_seed": "local", "sealed_stock_roles": "receipts",
               "business_events": "events", "versioned_reported_business": "versioned_business",
               "sealed_kr_stock_flow": "kr_stock_flow_source"}[binding["source"]]
        if binding["input_sha256"] != result["input_hashes"][key]:
            raise ValueError("source_input_hash_mismatch")
        if binding['source'] == 'versioned_reported_business':
            if (versioned is None or binding['original_source_artifact_sha256'] != versioned['original_source_artifact_sha256']
                    or binding['current_eligibility_sha256'] != digest(versioned['eligibility'])
                    or binding['original_occurrence_graph'] != versioned['source_graph'][fact['fact_id']]
                    or binding['source_scope'] != 'issuer_business_only_no_current_price_or_security_valuation'):
                raise ValueError('versioned_business_source_graph_mismatch')
    if result["numeric_registry_graph"] != [{"fact_id": r["fact_id"], "field_path": r["field_path"],
            "registry_entry_sha256": digest(r), "source_node_sha256": digest(result["source_graph"][r["fact_id"]])}
            for r in stock["numeric_registry"]]:
        raise ValueError("numeric_source_graph_mismatch")
    if "event_source" in result or versioned is not None:
        from scripts.m12dk_current_source_authority import earnings_lineage_receipt
        refs = {r.ref_id for r in evidence.evidence if r.source_ref.startswith("stock.fact_catalog.event:")}
        refs.update(r.ref_id for r in evidence.evidence if r.source_ref.startswith("stock.fact_catalog.earnings:")
            and earnings_lineage_receipt(r.model_dump(mode="json"), stock, result["packet"])["status"] == "PASS")
        if versioned is not None:
            refs.update('canonical:' + f['fact_id'] for f in versioned['facts'])
        actual = [r["ref_id"] for r in result["observed_business_union"] if r["status"] == "PASS"]
        if set(actual) != refs or len(actual) != len(refs) or result["observed_business_cardinality"] != len(refs):
            raise ValueError("observed_business_union_replay_mismatch")
    if result["status"] == "PASS" and (result["mandatory_missing"] or not result["observed_business_cardinality"]):
        raise ValueError("mandatory_stock_contract_failed")
    return result["status"] == "PASS"
