"""Compose the sealed KR8 and company research NO-SEND messages without replaying providers."""

import argparse
from difflib import SequenceMatcher, unified_diff
from hashlib import sha256
import json
from pathlib import Path
from zipfile import ZipFile

from app.services.cross_market_decision_engine_service import DecisionEvidencePacket
from app.services.sr_no_send_message import compose_accepted_support, compose_dated_reference
from app.services.unified_snapshot_contract import digest
from scripts.m12ds_r2_ranges import materialize_ranges


COMMON_SHA = "d16bf0cef5a4f4debc18b720c33c37f319f736a74791c40d2d6f5c3f84c414f7"
KR9_QA_SHA = "38e43cdbb289f56ad54f612d2cbe59086d5e39a93dc8666a67cfe5ccdda9ebce"
MODEL_A_SHA = "0433620a431f26dcf79ef319426c45bde24c3454c648e00cce357a0f1054a34b"


def sha(data):
    return sha256(data).hexdigest()


def read_json(path):
    return json.loads(path.read_bytes())


def checked_zip(path, expected):
    if sha(path.read_bytes()) != expected:
        raise ValueError("sr_closure_input_zip_drift")
    return ZipFile(path)


def _read_timing(run, ticker, source):
    folder = run / "b2" / ticker
    row = read_json(folder / "accepted.json")
    auth = read_json(folder / "authorization.json")
    request = read_json(folder / "request.json")
    provider = request["provider_request"]
    context = provider["input"]
    judgment = row["output"]["new_buyer_shadow"]
    timing = judgment["timing_context"]
    source_security = source["valuation_view"]["security_id"]
    if (row["status"] != "PASS" or row["ticker"] != ticker or context["ticker"] != ticker
            or row["security_id"] != auth["security_id"] or context["security_id"] != source_security
            or auth["security_id"] != source_security
            or context["source_generation"] != source["fresh_run_id"]
            or row["request_sha256"] != auth["request_sha256"] or digest(provider) != auth["request_sha256"]
            or row["authorization_sha256"] != digest(auth) or row["output_sha256"] != digest(row["output"])
            or context["timing_context"] != timing):
        raise ValueError("sr_closure_archived_b2_binding")
    return timing, auth


def _archived_roles(role_root, sealed_proofs):
    lookup = {e["receipt_sha256"]: e for roles in sealed_proofs.values() for e in roles.values()}
    observed = {}
    for file in role_root.glob("role-*.receipt.json"):
        row = read_json(file)
        pin = digest(row)
        if pin in lookup:
            observed[pin] = row["completed_at"]
    if observed.keys() != lookup.keys():
        raise ValueError("sr_closure_archived_role_observation_missing")
    return observed


def _accepted_row(run, ticker, source, original, timing, auth, batch):
    frozen = run / "render/canonical/sealed"
    context = read_json(frozen / f"requests/pass-b/kr/batch-{batch:02d}/subject-context.json")[ticker]
    validation = frozen / f"validated/B/{batch}"
    decision = read_json(validation / "accepted.json")[ticker]
    if (read_json(validation / f"{ticker}-policy-validation.json")["status"] != "PASS"
            or digest(decision) != auth["pass_b_sha256"]):
        raise ValueError("sr_closure_archived_b_selection_unqualified")
    entries = materialize_ranges(context["r2_valuation"], context["r2_eligible_range_catalog"],
                                 decision["tactical_choice"])
    packet = DecisionEvidencePacket.model_validate(source["evidence_packet"])
    text, row = compose_accepted_support(original, packet=packet, source=source, entries=entries,
        tactical_choice=decision["tactical_choice"], timing=timing)
    stock = source["packet"]["stocks"][0]
    matches = [zone for zone in stock["chart_context"]["structure"]["nearest_supports"]
        if (zone["zone_low"], zone["zone_high"]) == (entries["tactical_watch_low"], entries["tactical_watch_high"])]
    if len(matches) != 1:
        raise ValueError("sr_closure_legacy_anchor_missing")
    zone = matches[0]
    return text, dict(source_refs=row.source_fact_ids, numeric_registry_keys=row.numeric_registry_keys,
        price_anchor_dates=zone["pivot_dates"], timeframe=zone["timeframe"],
        zone_range=[entries["tactical_watch_low"], entries["tactical_watch_high"]], currency=entries["tactical_currency"])


def write_output(path, data):
    with path.open("xb") as out:
        out.write(data.encode())


def summarize(original, output, *, ticker, mode, timing, new_rows, block, proof):
    older, newer = original.splitlines(), output.splitlines()
    operations = SequenceMatcher(None, older, newer, autojunk=False).get_opcodes()
    inserted = [line for tag, _, _, start, end in operations if tag == "insert"
                for line in newer[start:end] if line]
    if any(tag not in {"equal", "insert"} for tag, *_ in operations) or inserted != new_rows:
        raise ValueError("sr_closure_original_message_line_changed")
    return dict(ticker=ticker, mode=mode, accepted_timing=timing, first_original_timing_blocker=block,
        existing_price_lines_preserved=True, new_current_or_trade_prices=0, NO_SEND=True,
        original_sha256=sha(original.encode()), output_sha256=sha(output.encode()), output_codepoints=len(output),
        output_utf16_units=len(output.encode("utf-16-le"))//2, added_nonblank_lines=new_rows,
        original_english_business_lines=sum(line.startswith("Reported ") for line in older), source_proof=proof)


def compose_kr8(common, qa, run, roles_path, output):
    prior = json.loads(common.read("A_KR9_REPLAY_PROOF.json"))
    roles = json.loads(common.read("ROLE_SOURCE_PROOF.json"))["KR"]
    unresolved = json.loads(common.read("KR4_UNRESOLVED_SR_DETAILS.json"))
    snap = prior["root_snapshot_sha256"]
    frozen = read_json(run / f"snapshots/{snap}.json")
    if digest(frozen) != snap:
        raise ValueError("sr_closure_original_snapshot_changed")
    binding = frozen["child_binding"]
    chart_session = binding["assessment_date"]
    stock_sources = frozen["collection"]["monitoring_input"]["stocks"]
    batches = {ticker: node["batch"] for node in read_json(run/"b/response.json")["output"]["rows"]
               for ticker in node["subjects"]}
    provenance = _archived_roles(roles_path, roles)
    differences, receipts = [], []
    directory = output / "KR8_NO_SEND"
    directory.mkdir()
    for proof in prior["proofs"]:
        ticker = proof["ticker"]
        baseline = qa.read(f"KR9_EXACT_MESSAGE_TEXTS/{ticker}.txt")
        if sha(baseline) != proof["before_text_sha256"] or sha(baseline) != prior["original_message_sha256"][ticker]:
            raise ValueError("sr_closure_original_message_changed")
        original = baseline.decode()
        source = stock_sources[ticker]
        timing, auth = _read_timing(run, ticker, source)
        source_roles = roles[ticker]
        completion = {tf: item["calendar_closed_count"] for tf, item in source_roles.items()}
        origin = {tf: provenance[item["receipt_sha256"]] for tf, item in source_roles.items()}
        receipt = dict(chart_as_of=chart_session, structure_origin_at=binding["cutoff"], source_observed_at=origin,
            adjustment="provider_adjusted_price_v1", bar_finality="SEALED_ROLE_HORIZONS_CALENDAR_CLOSED",
            completed_bars=completion, source_roles=source_roles)
        if ticker not in unresolved:
            text, tactical = _accepted_row(run, ticker, source, original, timing, auth, batches[ticker])
            if sha(text.encode()) != proof["replay_text_sha256"]:
                raise ValueError("sr_closure_prior_accepted_render_drift")
            lines = proof["added_line"]
            receipt.update(tactical, selected=timing["selected"], price_basis="adjusted_close")
            mode, blocker = "ACCEPTED_B2_SELECTED_SUPPORT", None
        else:
            replay = unresolved[ticker]
            if (replay["historical_session"] != chart_session or replay["completed_bars"] != completion
                    or replay["original_B2"] != timing["state"] or replay["original_B2_reason"] != timing["reason"]
                    or replay["NO_SEND"] is not True or replay["research_only_dated_v3_status"] != "ELIGIBLE_SR_ONLY"):
                raise ValueError("sr_closure_archived_research_binding")
            section = replay["research_only_section"]
            quote = source["packet"]["stocks"][0]["current_price_context"]
            if (quote["as_of_date"], quote["price_basis"], quote["currency"]) != (chart_session, "adjusted_close", "KRW"):
                raise ValueError("sr_closure_archived_structure_basis_unqualified")
            text = compose_dated_reference(original, ticker=ticker, chart_session=chart_session,
                origin_at=binding["cutoff"], basis_close=quote["current_price"], completed=completion,
                section=section, bindings=replay["research_only_bindings"])
            lines = section.splitlines()
            receipt["zones"] = replay["research_only_bindings"]
            mode, blocker = "DATED_V3_REFERENCE_ONLY", replay["original_B2_reason"]
        write_output(directory / f"{ticker}.txt", text)
        receipts.append(summarize(original, text, ticker=ticker, mode=mode, timing=timing["state"],
            new_rows=lines, block=blocker, proof=receipt))
        differences.extend(unified_diff(original.splitlines(), text.splitlines(), n=1, lineterm="",
            fromfile=f"original/{ticker}.txt", tofile=f"KR8_NO_SEND/{ticker}.txt"))
    market = qa.read("KR9_EXACT_MESSAGE_TEXTS/MARKET_KR.txt")
    if sha(market) != prior["original_message_sha256"]["MARKET_KR"]:
        raise ValueError("sr_closure_original_market_message_changed")
    write_output(output/"A_KR8_MESSAGE_DIFF.patch", "\n".join(differences)+"\n")
    return receipts


def compose_company(common, model, daily_body, output):
    sample = json.loads(common.read("C_DONGKOOK_DWM_AND_SR.json"))
    original = common.read("E_EXACT_USER_NO_SEND_PREVIEW.md").decode()
    model_a = json.loads(model.read("ADJUDICATION_MODEL_RESPONSE.json"))
    axes = [model_a[key]["state"] for key in ("overall", "newbuyer", "holder_virtual")]
    ticker, chart_session = sample["ticker"], sample["chart_basis_session"]
    sources = sample["DWM"]
    daily = daily_body.read_bytes()
    if (sha(daily) != sources["daily"]["response_sha256"] or sample["pivot_partial_bar_count"] != 0
            or sample["current_close_qualified"] is not False or sample["model_reanalysis"] is not False
            or model_a["ticker"] != ticker or model_a["NO_SEND"] is not True
            or axes != ["HOLD", "WAIT", "HOLDABLE"]):
        raise ValueError("sr_closure_company_origin_unqualified")
    body = json.loads(daily)
    resolved = body["resolved_symbol"]
    if (resolved["code"], resolved["market"], resolved["exchange"], body["meta"]["adjusted"]) != (
            ticker, "KR", sample["exchange"], True):
        raise ValueError("sr_closure_company_security_mismatch")
    matches = [row for row in body["periods"]["daily"] if row["date"] == chart_session]
    completion = {tf: item["completed_count"] for tf, item in sources.items()}
    if (len(matches) != 1 or sources["daily"]["last_completed_label"] != chart_session
            or any(item["status"] != "AVAILABLE" or not item["adjusted"] for item in sources.values())):
        raise ValueError("sr_closure_company_chart_completion_missing")
    research = sample["disclosed"]
    text = compose_dated_reference(original, ticker=ticker, chart_session=chart_session,
        origin_at=sample["analyst_source_snapshot"], basis_close=matches[0]["close"], completed=completion,
        section=research["section"], bindings=research["numeric_bindings"], embedded_research=True)
    write_output(output/"B_DONGKOOK_EXACT_NO_SEND.md", text)
    return summarize(original, text, ticker=ticker, mode="DATED_V3_AFTER_MODEL_A", timing=" / ".join(axes),
        new_rows=[], block="valuation_source_live_intent_required", proof=dict(chart_as_of=chart_session,
            source_observed_at={tf:item["observed_at"] for tf,item in sources.items()},
            structure_origin_at=sample["analyst_source_snapshot"], currency="KRW", completed_bars=completion,
            adjustment="provider_adjusted_price_v1", bar_finality="HISTORICAL_REFERENCE_NOT_OFFICIAL_FINAL_CLOSE",
            zones=research["numeric_bindings"], accepted_model_a_as_of=model_a["as_of"],
            source_response_sha256={tf:item["response_sha256"] for tf,item in sources.items()},
            additional_source_consumed_by_model_a=False, distinct_stock_reference=sample["prior_stock_close"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("common", "qa", "model-a", "kr-run", "kr-role-receipts", "daily-body", "out"):
        parser.add_argument("--"+arg, type=Path, required=True)
    args = parser.parse_args()
    with checked_zip(args.common, COMMON_SHA) as common, checked_zip(args.qa, KR9_QA_SHA) as qa, \
            checked_zip(args.model_a, MODEL_A_SHA) as model:
        rows = compose_kr8(common, qa, args.kr_run, args.kr_role_receipts, args.out)
        rows.append(compose_company(common, model, args.daily_body, args.out))
    write_output(args.out/"C_ELIGIBILITY_BLOCKERS.json", json.dumps(rows, ensure_ascii=False, indent=2)+"\n")


if __name__ == "__main__":
    main()
