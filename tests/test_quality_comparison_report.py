"""Meaningful report boundaries; no model, provider or production runtime."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

import pytest

from app.services.quality_comparison_report import write_comparison_report


def save(root, name, value):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return path


def stage(root, name, rows=None, **extra):
    output = dict(generation_id="generation", **extra)
    if rows is not None:
        output["rows"] = rows
    return save(root, name + "/response.json", dict(status="PASS", output=output, stage=name))


def terminal(root, *, market="kr", messages=None, limited=None, **extra):
    binding = dict(market=market, cutoff="2026-12-10T07:04:05+00:00", source_generation="old-source")
    if limited:
        binding["limitation_subjects"] = limited
    return save(root, "terminal.json", dict(status="RENDER_VERIFIED_NO_SEND", child_binding=binding,
        normal_messages_sent=False, messages=messages or [], **extra))


def roots(tmp_path):
    baseline, candidate = tmp_path / "old", tmp_path / "new"
    baseline.mkdir()
    candidate.mkdir()
    return baseline, candidate, tmp_path / "report"


def compare(tmp_path, baseline, candidate, output, **metadata):
    return write_comparison_report(baseline_root=baseline, candidate_root=candidate,
                                   output_root=output, metadata=dict(mode="FULL", **metadata))


def rows_for(report, ticker, stage_name):
    return [r for r in report["comparisons"] if r["ticker"] == ticker and r["stage"] == stage_name]


def tree_hashes(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


def test_recovered_singletons_match_combined_batch_by_subject(tmp_path):
    old, new, output = roots(tmp_path)
    for root in (old, new):
        terminal(root)
    values = {"047810": {"thesis": "회복의 반대 근거도 관측"}, "086280": {"thesis": "현금 흐름"}}
    stage(old, "core", [dict(batch=10, subjects=["047810"], output=dict(cores={"047810": values["047810"]})),
                        dict(batch=11, subjects=["086280"], output=dict(cores={"086280": values["086280"]}))])
    stage(new, "core", [dict(batch=3, subjects=list(values), output=dict(cores=values))])
    save(old, "core/model-3/attempt-1/receipt.json", {"status": "TIMEOUT", "accepted": False})
    report = compare(tmp_path, old, new, output)
    assert len(report["comparisons"]) == 2
    assert all(r["state"] == "UNCHANGED" for r in report["comparisons"])
    assert all(r["batch_provenance_changed"] for r in report["comparisons"])
    assert any(r["relative_path"].endswith("receipt.json") for r in report["artifacts"]["baseline"])
    assert any(r["axis"] == "batch_partition" for r in report["comparison_limits"])


def test_limited_subject_not_missing_normal_b_or_b2(tmp_path):
    old, new, output = roots(tmp_path)
    for root in (old, new):
        terminal(root, market="us", limited=["WRD"])
        stage(root, "a", [dict(batch=5, output=dict(classifications={"WULF": {"tier": "A"}},
                                                    limits={"WRD": {"reason": "자료 최신성 제한"}}))])
        stage(root, "b2", {}, limitation_decisions={"WRD": {"holder": "LIMITED"}})
    report = compare(tmp_path, old, new, output)
    assert rows_for(report, "WRD", "b")[0]["state"] == "LIMITED_NO_ORDINARY_MODEL_OUTPUT"
    assert rows_for(report, "WRD", "b2")[0]["baseline_kind"] == "LIMITED"
    assert not any(r["state"] in {"BASELINE_ONLY", "CANDIDATE_ONLY"} for r in report["comparisons"])
    assert report["observations"]["candidate"]["ordinary_b2_outputs"] == 0


def test_b2_mapping_full_reason_diff_and_authority_not_semantic(tmp_path):
    old, new, output = roots(tmp_path)
    suffix = " 현금은 완충이며 아직 회복 지속성은 미확인이다."
    before = "위험" * 230 + suffix
    after = "반대 근거까지 보존한 설명" + before
    for root, text in ((old, before), (new, after)):
        terminal(root)
        result = dict(status="PASS", request_sha256="request-" + root.name,
                      output=dict(new_buyer_shadow=dict(economic_reason=text)), wire_output={"kept": True})
        stage(root, "b2", {"006400": dict(authorization="SECRET_NOT_IN_DIFF", result=result)})
        save(root, "b2/006400/accepted.json", result)
        save(root, "b2/006400/request.json", {"input": "preserved"})
    snapshot = {"old": tree_hashes(old), "new": tree_hashes(new)}
    report = compare(tmp_path, old, new, output)
    row = rows_for(report, "006400", "b2")[0]
    text = (output / row["diff"]).read_text(encoding="utf-8")
    assert before in text and after in text
    assert "SECRET_NOT_IN_DIFF" not in text
    assert row["changed_paths"] == ["/new_buyer_shadow/economic_reason"]
    assert {"old": tree_hashes(old), "new": tree_hashes(new)} == snapshot
    assert report["original_files_read_unchanged"]
    assert report["quality_status"] == "HUMAN_REVIEW_PENDING"


def test_b2_incomplete_aggregate_preserves_individual_accepted(tmp_path):
    old, new, output = roots(tmp_path)
    terminal(old)
    save(new, "b2/request.json", {"market": "kr"})
    result = dict(status="PASS", output={"new_buyer_shadow": {"economic": "WAIT"}})
    stage(old, "b2", {"006400": {"result": result}})
    save(new, "b2/006400/accepted.json", result)
    report = compare(tmp_path, old, new, output, execution_kind="LIVE_MODEL")
    row = rows_for(report, "006400", "b2")[0]
    assert row["state"] == "UNCHANGED"
    assert row["candidate_provenance"]["aggregate_response_absent"]
    assert report["observations"]["candidate"]["terminal_present"] is False
    assert report["actual_live_execution_verified_by_report"] is False


def test_b2_duplicate_accepted_disagreement_is_not_silently_selected(tmp_path):
    old, new, output = roots(tmp_path)
    terminal(old)
    terminal(new)
    stage(old, "b2", {"006400": {"result": dict(status="PASS", output={"value": "A"})}})
    save(old, "b2/006400/accepted.json", dict(status="PASS", output={"value": "B"}))
    with pytest.raises(ValueError, match="b2_accepted_response_disagrees"):
        compare(tmp_path, old, new, output)
    assert not output.exists()


def test_messages_capture_real_text_holder_and_generation_only_change(tmp_path):
    old, new, output = roots(tmp_path)
    message = dict(message_id="006400", NO_SEND=True, text="삼성SDI 📉\n보유 지속과 선제 축소 비교",
                   generation_id="old", plan_sha256="old", personal_holder={"reason": "HOLD의 보상"},
                   summary_row={"plan_sha256": "old", "holder": "HOLD"}, telegram_parts=["part"])
    terminal(old, messages=[message])
    changed = deepcopy(message)
    changed.update(generation_id="new", plan_sha256="new", telegram_parts=["part", "part2"])
    changed["summary_row"]["plan_sha256"] = "new"
    terminal(new, messages=[changed])
    report = compare(tmp_path, old, new, output, execution_kind="OFFLINE_RENDER")
    row = rows_for(report, "006400", "render")[0]
    assert row["state"] == "UNCHANGED"
    assert (output / row["message_files"]["after"]).read_text() == message["text"]
    assert report["model_calls_during_report"] == 0
    assert report["operational_result"] is False


def test_render_without_terminal_uses_actual_render_messages(tmp_path):
    old, new, output = roots(tmp_path)
    terminal(old, messages=[dict(message_id="SUMMARY_KR", NO_SEND=True, text="기존 Summary V5")])
    stage(old, "validate", status="PASS", message_count=1)
    save(new, "render/request.json", {"market": "kr"})
    stage(new, "render", messages=[dict(message_id="SUMMARY_KR", NO_SEND=True, text="새 Summary V6 · 방법별 미채택 근거")])
    report = write_comparison_report(baseline_root=old, candidate_root=new, output_root=output,
                                    metadata={"mode": "RENDER", "execution_kind": "OFFLINE_RENDER"})
    row = rows_for(report, "SUMMARY_KR", "render")[0]
    assert row["state"] == "CHANGED"
    assert "새 Summary V6" in (output / row["diff"]).read_text()
    assert report["observations"]["candidate"]["terminal_status"] is None
    assert all(row["stage"] == "render" for row in report["comparisons"])


def test_metadata_never_upgrades_synthetic_or_stage_to_live_success(tmp_path):
    old, new, output = roots(tmp_path)
    for root in (old, new):
        terminal(root, model_acceptances=dict(consumed=2, physical_attempts=2, unissued=0))
    report = write_comparison_report(baseline_root=old, candidate_root=new, output_root=output,
        metadata={"mode": "STAGE", "execution_kind": "SYNTHETIC", "through_stage": "CORE", "claimed_success": True})
    assert report["observations"]["candidate"]["model_counters_as_recorded"]["consumed"] == 2
    assert not report["actual_live_execution_verified_by_report"]
    assert "단일 B2" in (output / "comparison.md").read_text()
    assert "투자 판단" in report["note"]


def test_scope_filter_keeps_market_summary_and_only_selected_subject(tmp_path):
    old, new, output = roots(tmp_path)
    for root in (old, new):
        terminal(root, messages=[dict(message_id="SUMMARY_KR", NO_SEND=True, text="요약")])
        stage(root, "core", [dict(batch=1, output=dict(cores={"006400": {"x": 1}, "000660": {"x": 2}}))])
        stage(root, "b", [dict(batch=1, output=dict(decisions={"006400": {"x": 3}}))])
    report = compare(tmp_path, old, new, output, selected_stages=["core"], selected_subjects=["006400"])
    assert {(r["ticker"], r["stage"]) for r in report["comparisons"]} == {("006400", "core"), ("SUMMARY_KR", "render")}


@pytest.mark.parametrize("position", ["root", "response", "output_parent", "attempt"])
def test_symlinks_rejected_before_output(tmp_path, position):
    old, new, output = roots(tmp_path)
    terminal(old)
    terminal(new)
    outside = tmp_path / "outside"
    outside.mkdir()
    if position == "root":
        link = tmp_path / "link"
        link.symlink_to(old, target_is_directory=True)
        old = link
    elif position == "response":
        source = stage(outside, "core", [])
        (old / "core").mkdir()
        (old / "core/response.json").symlink_to(source)
    elif position == "output_parent":
        link = tmp_path / "link"
        link.symlink_to(outside, target_is_directory=True)
        output = link / "report"
    else:
        source = save(outside, "receipt.json", {"status": "TIMEOUT"})
        directory = old / "core/model-1/attempt-1"
        directory.mkdir(parents=True)
        (directory / "receipt.json").symlink_to(source)
    with pytest.raises(ValueError, match="symlink"):
        compare(tmp_path, old, new, output)
    assert not output.exists()


@pytest.mark.parametrize("location", ["baseline", "candidate", "exists"])
def test_overlap_and_overwrite_rejected(tmp_path, location):
    old, new, output = roots(tmp_path)
    terminal(old)
    terminal(new)
    if location == "exists":
        output.mkdir()
        save(output, "keep.json", {"original": True})
    else:
        output = (old if location == "baseline" else new) / "report"
    with pytest.raises(ValueError, match="output_(overlaps_input|exists)"):
        compare(tmp_path, old, new, output)
    if location == "exists":
        assert json.loads((output / "keep.json").read_text()) == {"original": True}


def test_missing_candidate_stage_remains_missing_and_input_hashes_verifiable(tmp_path):
    old, new, output = roots(tmp_path)
    terminal(old)
    terminal(new)
    stage(old, "b", [dict(batch=1, output=dict(decisions={"006400": {"reason": "기존 수락본"}}))])
    report = compare(tmp_path, old, new, output, baseline_code="old", candidate_code="new",
                     baseline_model="model-high", candidate_model="model-high")
    assert rows_for(report, "006400", "b")[0]["state"] == "BASELINE_ONLY"
    assert report["observations"]["candidate"]["stage_statuses"]["b"] is None
    assert next(r for r in report["comparison_limits"] if r["axis"] == "code")["state"] == "CHANGED"
    for row in report["artifacts"]["baseline"]:
        assert hashlib.sha256((old / row["relative_path"]).read_bytes()).hexdigest() == row["sha256"]
    assert json.loads((output / "comparison.json").read_text()) == report


def test_duplicate_semantic_subject_is_not_hidden_by_batch_id(tmp_path):
    old, new, output = roots(tmp_path)
    terminal(old)
    terminal(new)
    stage(old, "core", [dict(batch=batch, output=dict(cores={"006400": {"x": batch}})) for batch in (1, 10)])
    with pytest.raises(ValueError, match="duplicate_subject_stage"):
        compare(tmp_path, old, new, output)
    assert not output.exists()


def test_consumer_comparison_protects_sealed_original_run_sibling_source(tmp_path):
    original = tmp_path / "original" / "run"
    baseline = original / "results" / "unified-snapshot-runs" / "consumer"
    candidate = tmp_path / "quality-trial" / "results" / "consumer"
    terminal(baseline)
    terminal(candidate)
    save(original, "source-seal.json", {"contract": "production-source-collection-seal-v1"})
    save(original, "source/production-frozen-source-plan.json", {"original": True})
    before = tree_hashes(original)
    output = original / "source" / "comparison"
    with pytest.raises(ValueError, match="output_overlaps_input"):
        write_comparison_report(baseline_root=baseline, candidate_root=candidate,
                                output_root=output, metadata={"mode": "FULL"})
    assert not output.exists()
    assert tree_hashes(original) == before


def test_quality_trial_sibling_report_is_allowed_without_original_seal_pair(tmp_path):
    original = tmp_path / "original" / "run"
    baseline = original / "results" / "unified-snapshot-runs" / "consumer"
    trial = tmp_path / "quality-trial"
    candidate = trial / "results" / "unified-snapshot-runs" / "consumer"
    terminal(baseline)
    terminal(candidate)
    save(original, "source-seal.json", {"contract": "production-source-collection-seal-v1"})
    save(original, "source/production-frozen-source-plan.json", {"original": True})
    output = trial / "comparison"
    report = write_comparison_report(baseline_root=baseline, candidate_root=candidate,
                                     output_root=output, metadata={"mode": "FULL"})
    assert report["status"] == "COMPARISON_WRITTEN"
    assert (output / "comparison.json").is_file()
