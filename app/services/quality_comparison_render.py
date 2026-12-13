"""Current pure rendering of verified old acceptances into a new test directory.

Old model decisions and their request markers stay old. Only rendering runs;
there is no source collection, model dispatch, acceptance creation, or delivery.
"""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

from app.services import quality_comparison_origin as origins
from app.services import production_b2_execution as execution
from app.services.new_buyer_request_owner import semantic_input
from app.services.production_message_renderer import finish_stock_message
from app.services.stock_render_context import legacy_render_context, read_legacy_accepted_subject
from app.services.quality_comparison_report import (
    _Reader, _json, _private_output_path, _safe_path, _safe_subject, _write_private_files,
)
from app.services.unified_snapshot_contract import digest
from app.services.vnext_execution_profile import profile_from_contract
from app.services.analysis_topology import BUSINESS, DECISION, INTEGRATED


def _error(reason):
    return ValueError("quality_compare_render_" + reason)


def _owned_scope(origin, *, subjects):
    from app.services.quality_comparison_owned_read import archived_owned_read

    return archived_owned_read(origin, subjects=subjects)


def _b2(reader, ticker):
    directory = reader.root / "b2" / _safe_subject(ticker)
    result = reader.json("b2/" + ticker + "/accepted.json")
    auth_record = reader.json("b2/" + ticker + "/authorization.json")
    request = reader.json("b2/" + ticker + "/request.json")
    if not all(isinstance(value, dict) for value in (result, auth_record, request)):
        raise _error("original_b2_incomplete:" + ticker)
    verified = execution.verify_accepted_artifact(directory, result, auth_record, archived=True)
    if verified != request:
        raise _error("original_b2_request_changed:" + ticker)
    authorization = execution.parse_authorization(
        auth_record, execution_profile=profile_from_contract(auth_record["execution_profile"]))
    if authorization.ticker != ticker:
        raise _error("original_b2_ticker_changed")
    return request, authorization, result


def _guidance(request):
    value = semantic_input(request)
    holder = value.get("personal_holder_context") or {}
    economy = ((value.get("valuation_method_owner") or {}).get("inputs") or {}).get("economic_review_context") or {}
    return dict(
        decision_comparison_version=value.get("decision_comparison_version"),
        entry_structure_comparison_present="entry_structure_comparison" in value,
        scenario_guidance_version=economy.get("scenario_guidance_version"),
        stock_bar_context_version=holder.get("stock_bar_context_version"),
        holder_comparison_version=holder.get("holder_comparison_version"),
        newly_added_model_guidance_applied=False,
        note="기존 모델 입력의 버전 표시만 보존한다. 없는 지침을 주입하거나 재렌더를 새 모델 판단으로 해석하지 않는다.",
    )


def _integrated_detail(record, reader, ticker):
    """Recover pure renderer inputs from verified derived views, never B2 auth."""
    from app.services import canonical_monitoring_domain as domain
    from app.services.accepted_stock_plan import bind_accepted_stock
    from app.services.cross_market_decision_engine_service import DecisionEvidencePacket
    from app.services.integrated_render_receipt import IntegratedDecisionRenderReceipt, verify_render_receipt
    from app.services.production_message_renderer import prepare_accepted_stock

    prefix = DECISION.lower() + '/' + _safe_subject(ticker) + '/'
    request = reader.json(prefix + 'derived-request.json')
    derived = reader.json(prefix + 'derived-decision.json')
    accepted = reader.json(prefix + 'accepted.json')
    receipt = IntegratedDecisionRenderReceipt.model_validate(reader.json(prefix + 'render-receipt.json'))
    verify_render_receipt(receipt, accepted, request)
    binding, snapshot = record['child_binding'], record['snapshot']
    if snapshot['child_binding'] != binding or digest(snapshot) != record['terminal']['messages'][0]['snapshot_sha256']:
        raise _error('integrated_snapshot_changed')
    source = snapshot['collection']['monitoring_input']
    stock = source['stocks'][ticker]
    packet = DecisionEvidencePacket.model_validate(stock['evidence_packet'])
    business = record['stage_responses'][BUSINESS]['value']['output']['derived_views'][ticker]
    core, classification = business['core'], business['classification']
    context, decision = derived['b_context'], derived['b_row']
    if (receipt.ticker != ticker or receipt.generation_id != binding['run_id']
            or receipt.source_generation_id != binding['source_generation']
            or receipt.core_sha256 != digest(core) or receipt.pass_a_sha256 != digest(classification)
            or receipt.pass_b_sha256 != digest(decision) or request != derived['b2_request']
            or context['r2_core_effects'] != core['effects']):
        raise _error('integrated_derived_source_changed:' + ticker)
    entries = domain.materialize_ranges(derived['ranges'],
        context['r2_eligible_range_catalog'], decision['tactical_choice'])
    if entries != derived['entries']:
        raise _error('integrated_calculation_changed:' + ticker)
    plan = bind_accepted_stock(ticker=ticker, packet=packet, generation=binding['run_id'],
        source_generation=binding['source_generation'], core=core, decision=decision,
        entries=entries, policy=domain.c.policy, capability=derived['capability'],
        ranges=derived['ranges'], detail=(classification, context, stock))
    prepared = prepare_accepted_stock(packet=packet, accepted=plan, source=stock,
        core=core, pass_a=classification, pass_b_context=context,
        forward=(source.get('forward_views') or {}).get(ticker),
        valuation_context=source['valuation_contexts'].get(ticker),
        market_context=source['markets'][binding['market']]['context'])
    if digest(prepared.entry_context) != semantic_input(request)['authority_digests']['context']:
        raise _error('integrated_render_context_changed:' + ticker)
    return prepared, request, receipt, accepted


def _detail(record, reader, ticker, *, include_summary, display_revision=None):
    integrated = record['child_binding'].get('analysis_topology') == INTEGRATED
    if integrated:
        prepared, request, authorization, result = _integrated_detail(record, reader, ticker)
    else:
        request, authorization, result = _b2(reader, ticker)
        prepared = legacy_render_context(reader.root, snapshot=record["snapshot"], terminal=record["terminal"],
            ticker=ticker, request=request, authorization=authorization, archived=True)
    private_holder = None
    if record.get("holder_context") is not None and record.get("stock_reference") is not None:
        private_holder = (deepcopy(record["holder_context"]), deepcopy(record["stock_reference"]))
    holder_status, holder_error = "NOT_APPLICABLE", None
    kwargs = dict(include_summary=include_summary)
    # A saved display revision belongs to that message. Old acceptances without
    # one retain their original detail presentation during a pure replay.
    original_message = next((message for message in record["terminal"]["messages"]
                             if message.get("message_id") == ticker), {})
    if display_revision is not None:
        kwargs["display_revision"] = display_revision
    elif original_message.get("display_revision") is not None:
        kwargs["display_revision"] = original_message["display_revision"]
    if private_holder is not None and not include_summary:
        kwargs["private_holder"] = private_holder
        holder_status = "RENDERED_FROM_ORIGINAL_ACCEPTED_CONTEXT"
    try:
        message = finish_stock_message(prepared, request, authorization, result, **kwargs)
    except ValueError as exc:
        # A holder-only rendering failure cannot erase an independently valid
        # company message; its old holder finding stays a separately labelled file.
        if "private_holder" not in kwargs or not str(exc).startswith("exact_holder_"):
            raise
        fallback = {key: value for key, value in kwargs.items() if key != "private_holder"}
        message = finish_stock_message(prepared, request, authorization, result, **fallback)
        holder_status, holder_error = "ORIGINAL_HOLDER_UNCHANGED_SEPARATE", str(exc)
    if private_holder is None and any(m.get("message_id") == ticker and "personal_holder" in m
                                      for m in record["terminal"]["messages"]):
        holder_status = "ORIGINAL_HOLDER_UNCHANGED_SEPARATE"
    from app.services.monitoring_summary import telegram_message_parts
    message.update(NO_SEND=True, snapshot_sha256=digest(record["snapshot"]))
    message["telegram_parts"] = telegram_message_parts(message)
    if message.get("message_id") != ticker or message.get("generation_id") != record["child_binding"]["run_id"]:
        raise _error("pure_render_original_binding_changed:" + ticker)
    return message, dict(status=("RENDERED_FROM_ORIGINAL_INTEGRATED_ACCEPTANCE" if integrated
                                else "RENDERED_FROM_ORIGINAL_ACCEPTANCE"), holder_status=holder_status,
        holder_error=holder_error, original_request_sha256=request["request_sha256"],
        original_accepted_sha256=digest(result), preserved_guidance=_guidance(request))


def _preserved_summary_revision(original_summary, requested):
    if requested is not None:
        return requested
    from app.services.investor_display import INVESTOR_DISPLAY_REVISIONS
    saved = ((original_summary.get("summary_binding") or {}).get("regular_context") or {}).get(
        "market_view", {}).get("display_revision")
    return saved if saved in INVESTOR_DISPLAY_REVISIONS else None


def _summary(record, reader, messages, *, display_revision=None):
    from app.services.monitoring_summary import summary_message, telegram_message_parts, verify_summary_message
    from app.services.preopen_roster import roster_projection
    from app.services.regular_summary_presentation import REGULAR_ACTION_SUMMARY_V7, project_regular_summary

    snapshot, terminal, binding = record["snapshot"], record["terminal"], record["child_binding"]
    subjects = list(record["proof"]["subjects"])
    stages = record["stage_responses"]
    integrated = binding.get('analysis_topology') == INTEGRATED
    b2_output = stages[DECISION if integrated else "B2"]["value"]["output"]
    cores, decisions = {}, {}
    for ticker in b2_output["rows"]:
        if integrated:
            # Cold origin verification already bound these to the actual model
            # raw bytes. Retain the original decision and never build B2 grants.
            business = stages[BUSINESS]['value']['output']['derived_views'][ticker]
            cores[ticker] = business['core']
            decisions[ticker] = b2_output['derived_company_decisions'][ticker]
            continue
        # The same verified archived B2 authority pins the old canonical CORE/B
        # values; the summary quotes those exact values without reaccepting them.
        _, auth, _ = _b2(reader, ticker)
        for stage, destination, pin in (("CORE", cores, auth.core_sha256), ("B", decisions, auth.pass_b_sha256)):
            batch, = [row for row in stages[stage]["value"]["output"]["rows"] if ticker in row["subjects"]]
            value = read_legacy_accepted_subject(reader.root / "b2/canonical/sealed",
                                                 stage=stage, batch=batch, ticker=ticker)
            if digest(value) != pin:
                raise _error("summary_original_acceptance_changed:" + ticker + ":" + stage)
            destination[ticker] = value
    market_rows = stages["MARKET"]["value"]["output"]["rows"]
    if len(market_rows) != 1:
        raise _error("summary_market_row_scope")
    roster = roster_projection(snapshot, digest(snapshot))
    original_summary, = [m for m in terminal["messages"] if m["message_id"] == "SUMMARY_" + binding["market"].upper()]
    display_revision = _preserved_summary_revision(original_summary, display_revision)
    context = project_regular_summary(market=binding["market"], generation=binding["run_id"],
        subjects=subjects, roster=roster, market_decision=market_rows[0]["output"],
        cores=cores, decisions=decisions, b2_rows=b2_output["rows"], presentation_version=REGULAR_ACTION_SUMMARY_V7,
        **({"display_revision": display_revision} if display_revision is not None else {}))
    completed = original_summary["summary_binding"]["completed"]
    by_id = {m["message_id"]: m for m in messages}
    market_message = by_id["MARKET_" + binding["market"].upper()]
    details = [by_id[t] for t in subjects if t in by_id]
    omitted = b2_output.get("unissued", {})
    message = summary_message(market=binding["market"], generation=binding["run_id"], subjects=subjects,
        messages=details, omitted=omitted, completed=completed, cutoff=binding["cutoff"],
        market_message=market_message, presentation_version=REGULAR_ACTION_SUMMARY_V7, regular_context=context)
    message.update(NO_SEND=True, snapshot_sha256=digest(snapshot))
    message["telegram_parts"] = telegram_message_parts(message)
    verify_summary_message(messages=[market_message, message, *details], market=binding["market"],
        subjects=subjects, omitted=omitted, expected_cutoff=binding["cutoff"],
        expected_generation=binding["run_id"], expected_completed=completed,
        expected_presentation=REGULAR_ACTION_SUMMARY_V7)
    return message, dict(status="RENDERED_SUMMARY_V7_FROM_ORIGINAL_ACCEPTANCES",
        presentation_version=REGULAR_ACTION_SUMMARY_V7,
        full_original_cohort=True, newly_added_model_guidance_applied=False)


def _render_scope(record, reader, selected, original, *, display_revision=None):
    """Use the unchanged common rendering functions inside owned-read scope."""
    proof, binding = record["proof"], record["child_binding"]
    subjects = list(proof["subjects"])
    replacements, outcomes, preserved_holders = {}, [], {}
    limited = set(proof.get("limited_subjects", []))
    included = binding.get("include_summary") is True
    original_by_id = {m["message_id"]: m for m in original}
    display_kwargs = {"display_revision": display_revision} if display_revision is not None else {}
    for ticker in subjects:
        row = dict(ticker=ticker, newly_added_model_guidance_applied=False)
        if ticker in limited:
            row["status"] = "ORIGINAL_LIMITATION_UNCHANGED"
        elif ticker not in selected:
            row["status"] = "ORIGINAL_UNSELECTED_UNCHANGED"
        elif ticker not in original_by_id:
            row["status"] = "ORIGINAL_UNISSUED_UNCHANGED"
            row["reason"] = "기존 미수락·미발행 결과를 이 렌더 시험에서 새로 수락하지 않는다."
        else:
            try:
                message, details = _detail(record, reader, ticker, include_summary=included, **display_kwargs)
                replacements[ticker] = message
                row.update(details)
                if details["holder_status"] == "ORIGINAL_HOLDER_UNCHANGED_SEPARATE":
                    preserved_holders[ticker] = original_by_id[ticker].get("personal_holder")
            except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
                row.update(status="RENDER_FAILED_ORIGINAL_UNCHANGED", error=type(exc).__name__ + ": " + str(exc))
        outcomes.append(row)
    messages = [replacements.get(m["message_id"], m) for m in original]
    summary_status = dict(status="NOT_APPLICABLE")
    if included:
        try:
            new_summary, summary_status = _summary(record, reader, messages, **display_kwargs)
            replacements[new_summary["message_id"]] = new_summary
            messages = [replacements.get(m["message_id"], m) for m in original]
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
            summary_status = dict(status="RENDER_FAILED_ORIGINAL_SUMMARY_UNCHANGED",
                                  error=type(exc).__name__ + ": " + str(exc))
    return replacements, outcomes, preserved_holders, messages, summary_status


def render_preserved(*, origin, output_root, selected_subjects=None, display_revision=None,
                     regular_run_root=None) -> dict:
    """Re-render verified preserved results, writing only a new isolated root.

    Requires the opaque original handle issued by inspect_origin. Redacted ZIP
    copies or caller-supplied dictionaries cannot be promoted to that handle.
    The output terminal is a QUALITY_* test artifact, never a production terminal.
    A named display revision explicitly compares new presentation only. Omission
    retains the saved detail revision and existing Summary behavior.
    """
    if display_revision is not None:
        from app.services.investor_display import REFINED_DISPLAY_REVISIONS
        if display_revision not in REFINED_DISPLAY_REVISIONS:
            raise _error("unsupported_display_revision")
    record = origins.origin_record(origin)
    # inspect_origin already checked the full original Source. Avoid another
    # whole-tree scan before pure rendering; the final verification below checks
    # the complete Source once more before writing any result.
    proof = deepcopy(record["proof"])
    reader = _Reader(record["consumer"])
    output = _private_output_path(Path(output_root))
    if output.exists():
        raise _error("output_exists")
    protected = [_safe_path(root) for root in (
        record["run_root"], record["runtime_root"], record["consumer"], record["snapshot_path"])]
    # Exact-research request, Stock receipt and COMMON_TRANSPORT can live beside
    # the common run root. Preserve those original directories as well.
    for original_path in record.get("critical", {}):
        original_path = _safe_path(Path(original_path))
        if not any(original_path.is_relative_to(root) for root in protected):
            protected.append(original_path.parent)
    if any(output.is_relative_to(root) or root.is_relative_to(output) for root in protected):
        raise _error("output_overlaps_original")
    subjects = list(proof["subjects"])
    if selected_subjects is None:
        selected = subjects
    else:
        if (not isinstance(selected_subjects, (list, tuple)) or not selected_subjects
                or len(set(selected_subjects)) != len(selected_subjects)
                or not set(selected_subjects) <= set(subjects)):
            raise _error("selected_subject_scope")
        selected = [_safe_subject(t) for t in selected_subjects]
    binding = record["child_binding"]
    original = deepcopy(record["terminal"]["messages"])
    if len({m["message_id"] for m in original}) != len(original):
        raise _error("original_duplicate_message")
    if any(m.get("NO_SEND") is not True for m in original):
        raise _error("original_no_send_required")
    scope_subjects = subjects if binding.get("include_summary") is True else selected
    # This process/thread-local read scope recognizes only verified owned bytes
    # and permitted deterministic derivatives. It grants no model dispatch and
    # does not rewrite old signatures, seals, accepted decisions, or requests.
    with _owned_scope(origin, subjects=tuple(scope_subjects)):
        replacements, outcomes, preserved_holders, messages, summary_status = _render_scope(
            record, reader, selected, original,
            **({"display_revision": display_revision} if display_revision is not None else {}))
        from app.services.investor_report_integration import attach_stock_report_context, preserved_report_context
        report_context = preserved_report_context(record, reader, regular_run_root=regular_run_root)
        attach_stock_report_context(list(replacements.values()), report_context)
    failed = any(row["status"] in {"RENDER_FAILED_ORIGINAL_UNCHANGED", "ORIGINAL_UNISSUED_UNCHANGED"}
                 or row.get("holder_status") == "ORIGINAL_HOLDER_UNCHANGED_SEPARATE" for row in outcomes)
    failed = failed or summary_status["status"] == "RENDER_FAILED_ORIGINAL_SUMMARY_UNCHANGED"
    status = "QUALITY_RENDER_PARTIAL_NO_SEND" if failed else "QUALITY_RENDER_COMPLETE_NO_SEND"
    verify_after = origins.verify_origin(origin, full_source=True)
    if verify_after != proof:
        raise _error("original_proof_changed")
    reader.unchanged()
    # Factual source scope remains original. This new test identity confers no
    # consumer acceptance or model invocation rights on the copied decisions.
    trial_binding = {key: deepcopy(binding[key]) for key in (
        "market", "assessment_date", "cutoff", "effective_at", "source_generation",
        "consumed_source_sha256", "source_relationship_sha256", "cohort_sha256",
        "limitation_subjects",
    ) if key in binding}
    trial_binding.update(run_id=output.name, original_run_id=binding["run_id"],
                         purpose="QUALITY_RENDER_NO_DISPATCH")
    result = dict(contract="isolated-quality-render-result-v1", status=status,
        quality_status="HUMAN_REVIEW_PENDING", execution_kind="OFFLINE_RENDER", trial_id=output.name,
        child_binding=trial_binding, original_child_binding=deepcopy(binding),
        origin_proof_sha256=digest(proof), original_snapshot_sha256=digest(record["snapshot"]),
        selected_subjects=selected, model_calls=0, new_financial_calls=0, NO_SEND=True,
        normal_messages_sent=False, failure_notifications_sent=False, operational_result=False,
        original_authority_reused_for_dispatch=False, newly_added_model_guidance_applied=False,
        outcomes=outcomes, summary=summary_status, messages=messages, messages_sha256=digest(messages),
        completion_meaning="REQUESTED_RENDER_SCOPE_FINISHED_NOT_ANALYSIS_QUALITY_OR_LIVE_SUCCESS",
        newly_rendered_message_count=len(replacements),
        original_unchanged_message_count=len(messages) - len(replacements),
        copied_market_status="ORIGINAL_MARKET_UNCHANGED", original_files_read_unchanged=True,
        note="COMPLETE는 요청한 렌더 범위를 처리했다는 뜻이다. 새 문안이 0개일 수도 있으며, 현재 공통 렌더러로 기존 수락 판단을 표시한 격리 시험을 새 모델 지침·새 판단의 품질 검증으로 해석하지 않는다. 변경하지 못한 항목은 원문 보존으로 명시했다.")
    if display_revision is not None:
        result["requested_display_revision"] = display_revision
    from app.services.investor_report import prepare_report_bundle

    report_receipt, report_files = prepare_report_bundle(messages, report_context=report_context)
    result['investor_report'] = report_receipt
    files = {
        "terminal.json": result,
        "render/response.json": dict(contract="isolated-quality-render-response-v1", stage="RENDER", status=status,
            generation_id=output.name, output=dict(messages=messages, finality_claim="NOT_CLAIMED",
                investor_report=report_receipt, newly_added_model_guidance_applied=False)),
        "render-report.json": {k: v for k, v in result.items() if k != "messages"},
    }
    for ticker, finding in preserved_holders.items():
        files["preserved-holders/" + _safe_subject(ticker) + ".json"] = dict(
            status="ORIGINAL_HOLDER_UNCHANGED_SEPARATE", newly_rendered=False, original=finding)
    rendered_files = {relative: _json(value) for relative, value in files.items()}
    rendered_files.update({'render/investor-report/' + name: body.decode('utf-8')
                           for name, body in report_files.items()})
    _write_private_files(output, rendered_files)
    return result
