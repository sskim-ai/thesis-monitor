"""Offline render behavior and original batch/subject-partition readback."""
from copy import deepcopy
from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import stat
from types import SimpleNamespace

import pytest

from app.services import quality_comparison_render as render
from app.services.stock_render_context import read_legacy_accepted_subject
from app.services.unified_snapshot_contract import digest


def save(root, path, value):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return target


def fake_origin(tmp_path, monkeypatch, *, limited=False, summary=False, holder=False):
    """A test-only origin boundary; production rejects this ordinary object."""
    source = tmp_path / "original"
    consumer = source / "consumer"
    consumer.mkdir(parents=True)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    snapshot_path = save(consumer, "snapshots/original.json", {})
    subjects = ["006400"] + (["WRD"] if limited else [])
    binding = dict(market="kr", run_id="original-analysis", source_generation="original-source",
                   cutoff="2026-12-10T05:17:18+00:00", assessment_date="2026-12-10", include_summary=summary)
    messages = [dict(message_id="MARKET_KR", generation_id=binding["run_id"], text="시장 원문", NO_SEND=True)]
    if summary:
        messages.append(dict(message_id="SUMMARY_KR", generation_id=binding["run_id"], text="기존 요약", NO_SEND=True))
    messages.append(dict(message_id="006400", generation_id=binding["run_id"], text="기존 종목 원문", NO_SEND=True,
                         **({"personal_holder": {"text": "기존 보유자 문안"}} if holder else {})))
    if limited:
        messages.append(dict(message_id="WRD", generation_id=binding["run_id"], text="최신성 제한 원문", NO_SEND=True))
    proof = dict(subjects=subjects, limited_subjects=["WRD"] if limited else [],
                 original_run_id=binding["run_id"], completed_original_verified=True)
    record = dict(consumer=consumer, run_root=source, runtime_root=runtime, snapshot_path=snapshot_path,
        snapshot={"child_binding": binding}, terminal={"messages": messages}, child_binding=binding,
        proof=proof, stage_responses={}, holder_context=None, stock_reference=None)
    handle = object()
    monkeypatch.setattr(render.origins, "origin_record", lambda value: record if value is handle else (_ for _ in ()).throw(ValueError("wrong handle")))
    monkeypatch.setattr(render.origins, "verify_origin", lambda value, **kwargs: deepcopy(proof))
    monkeypatch.setattr(render, "_owned_scope", lambda value, **kwargs: nullcontext())
    return handle, record


def fake_detail(record, reader, ticker, *, include_summary):
    message = dict(message_id=ticker, generation_id=record["child_binding"]["run_id"], text="현재 렌더 문안", NO_SEND=True)
    return message, dict(status="RENDERED_FROM_ORIGINAL_ACCEPTANCE", holder_status="NOT_APPLICABLE",
                         preserved_guidance={"newly_added_model_guidance_applied": False})


def test_plain_origin_dictionary_is_not_accepted(tmp_path):
    with pytest.raises(ValueError, match="live_verified_original_required"):
        render.render_preserved(origin={"verified": True}, output_root=tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_new_detail_and_wrds_original_limitation_remain_distinct(tmp_path, monkeypatch):
    origin, record = fake_origin(tmp_path, monkeypatch, limited=True)
    original = deepcopy(record)
    called = []
    def detail(*args, **kwargs):
        called.append(args[2])
        return fake_detail(*args, **kwargs)
    monkeypatch.setattr(render, "_detail", detail)
    result = render.render_preserved(origin=origin, output_root=tmp_path / "trial-1")
    assert called == ["006400"]
    assert result["status"] == "QUALITY_RENDER_COMPLETE_NO_SEND"
    assert result["outcomes"][1]["status"] == "ORIGINAL_LIMITATION_UNCHANGED"
    assert result["messages"][-1] == original["terminal"]["messages"][-1]
    assert result["messages"][1]["text"] == "현재 렌더 문안"
    assert result["model_calls"] == result["new_financial_calls"] == 0
    assert result["child_binding"]["run_id"] == "trial-1"
    assert result["original_child_binding"]["run_id"] == "original-analysis"
    assert result["quality_status"] == "HUMAN_REVIEW_PENDING"
    assert record == original


def test_failure_keeps_original_not_a_fake_new_acceptance(tmp_path, monkeypatch):
    origin, record = fake_origin(tmp_path, monkeypatch)
    monkeypatch.setattr(render, "_detail", lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("original_pin_mismatch")))
    result = render.render_preserved(origin=origin, output_root=tmp_path / "trial")
    assert result["status"] == "QUALITY_RENDER_PARTIAL_NO_SEND"
    assert result["messages"] == record["terminal"]["messages"]
    assert result["outcomes"][0]["status"] == "RENDER_FAILED_ORIGINAL_UNCHANGED"
    assert "original_pin_mismatch" in result["outcomes"][0]["error"]
    assert result["newly_added_model_guidance_applied"] is False


def test_selected_detail_and_new_summary_are_explicit_scopes(tmp_path, monkeypatch):
    origin, record = fake_origin(tmp_path, monkeypatch, summary=True)
    record["proof"]["subjects"].append("000660")
    record["terminal"]["messages"].append(dict(message_id="000660", text="미선택 원문", NO_SEND=True))
    monkeypatch.setattr(render, "_detail", fake_detail)
    seen = []
    def summary(record, reader, messages):
        seen.extend(messages)
        return dict(message_id="SUMMARY_KR", generation_id="original-analysis", text="현재 Summary V6", NO_SEND=True), {
            "status": "RENDERED_SUMMARY_V6_FROM_ORIGINAL_ACCEPTANCES", "full_original_cohort": True}
    monkeypatch.setattr(render, "_summary", summary)
    result = render.render_preserved(origin=origin, output_root=tmp_path / "trial", selected_subjects=["006400"])
    assert result["outcomes"][1]["status"] == "ORIGINAL_UNSELECTED_UNCHANGED"
    assert any(m["text"] == "미선택 원문" for m in seen)
    assert result["messages"][1]["text"] == "현재 Summary V6"
    assert result["status"] == "QUALITY_RENDER_COMPLETE_NO_SEND"


def test_summary_failure_is_partial_and_keeps_exact_old_summary(tmp_path, monkeypatch):
    origin, record = fake_origin(tmp_path, monkeypatch, summary=True)
    monkeypatch.setattr(render, "_detail", fake_detail)
    monkeypatch.setattr(render, "_summary", lambda *args: (_ for _ in ()).throw(ValueError("summary_pin")))
    result = render.render_preserved(origin=origin, output_root=tmp_path / "trial")
    assert result["status"] == "QUALITY_RENDER_PARTIAL_NO_SEND"
    assert result["messages"][1] == record["terminal"]["messages"][1]
    assert result["summary"]["status"] == "RENDER_FAILED_ORIGINAL_SUMMARY_UNCHANGED"


def test_unresolved_holder_stays_separate_from_new_company_message(tmp_path, monkeypatch):
    origin, record = fake_origin(tmp_path, monkeypatch, holder=True)
    def detail(*args, **kwargs):
        message, outcome = fake_detail(*args, **kwargs)
        outcome["holder_status"] = "ORIGINAL_HOLDER_UNCHANGED_SEPARATE"
        return message, outcome
    monkeypatch.setattr(render, "_detail", detail)
    output = tmp_path / "trial"
    result = render.render_preserved(origin=origin, output_root=output)
    assert result["status"] == "QUALITY_RENDER_PARTIAL_NO_SEND"
    assert "personal_holder" not in result["messages"][1]
    preserved = json.loads((output / "preserved-holders/006400.json").read_text())
    assert preserved["newly_rendered"] is False
    assert preserved["original"] == record["terminal"]["messages"][1]["personal_holder"]


def test_modified_origin_after_render_stops_before_any_output(tmp_path, monkeypatch):
    origin, _ = fake_origin(tmp_path, monkeypatch)
    monkeypatch.setattr(render, "_detail", fake_detail)
    previous = render.origins.verify_origin
    def verify(handle, **kwargs):
        assert kwargs == {"full_source": True}
        raise ValueError("critical_original_bytes_changed")
    monkeypatch.setattr(render.origins, "verify_origin", verify)
    with pytest.raises(ValueError, match="critical_original_bytes_changed"):
        render.render_preserved(origin=origin, output_root=tmp_path / "trial")
    assert not (tmp_path / "trial").exists()


def test_owned_read_encloses_detail_and_summary_and_final_source_check_is_once(tmp_path, monkeypatch):
    origin, record = fake_origin(tmp_path, monkeypatch, summary=True)
    record["proof"]["subjects"].append("000660")
    record["terminal"]["messages"].append(dict(message_id="000660", text="미선택 원문", NO_SEND=True))
    active, events = [], []
    @contextmanager
    def scope(handle, *, subjects):
        assert handle is origin and subjects == ("006400", "000660")
        active.append(True)
        events.append("enter")
        try:
            yield
        finally:
            active.pop()
            events.append("exit")
    def detail(*args, **kwargs):
        assert active
        events.append("detail")
        return fake_detail(*args, **kwargs)
    def summary(record, reader, messages):
        assert active
        events.append("summary")
        return deepcopy(record["terminal"]["messages"][1]), {"status": "RENDERED_SUMMARY_V6_FROM_ORIGINAL_ACCEPTANCES"}
    def verify(handle, *, full_source):
        assert handle is origin and full_source is True and not active
        events.append("final_full_source")
        return deepcopy(record["proof"])
    monkeypatch.setattr(render, "_owned_scope", scope)
    monkeypatch.setattr(render, "_detail", detail)
    monkeypatch.setattr(render, "_summary", summary)
    monkeypatch.setattr(render.origins, "verify_origin", verify)
    render.render_preserved(origin=origin, output_root=tmp_path / "trial", selected_subjects=["006400"])
    assert events == ["enter", "detail", "summary", "exit", "final_full_source"]


def test_owned_read_scope_rejection_prevents_render_and_output(tmp_path, monkeypatch):
    origin, _ = fake_origin(tmp_path, monkeypatch)
    @contextmanager
    def denied(handle, *, subjects):
        raise ValueError("owned_source_changed")
        yield  # pragma: no cover
    monkeypatch.setattr(render, "_owned_scope", denied)
    monkeypatch.setattr(render, "_detail", lambda *args, **kwargs: pytest.fail("must not render"))
    with pytest.raises(ValueError, match="owned_source_changed"):
        render.render_preserved(origin=origin, output_root=tmp_path / "trial")
    assert not (tmp_path / "trial").exists()


@pytest.mark.parametrize("kind", ["original", "runtime", "symlink", "exists"])
def test_output_safety_and_no_overwrite(tmp_path, monkeypatch, kind):
    origin, record = fake_origin(tmp_path, monkeypatch)
    output = tmp_path / "trial"
    if kind == "original":
        output = record["run_root"] / "trial"
    elif kind == "runtime":
        output = record["runtime_root"] / "trial"
    elif kind == "symlink":
        output.symlink_to(record["consumer"], target_is_directory=True)
    else:
        output.mkdir()
        save(output, "keep.json", {"original": True})
    with pytest.raises(ValueError, match="(output_|symlink)"):
        render.render_preserved(origin=origin, output_root=output)
    if kind == "exists":
        assert json.loads((output / "keep.json").read_text()) == {"original": True}


def test_external_exact_request_and_stock_original_directory_is_protected(tmp_path, monkeypatch):
    origin, record = fake_origin(tmp_path, monkeypatch)
    external = tmp_path / "original-private-requests"
    original = save(external, "request.json", {"bound": "original Stock context"})
    record["critical"] = {str(original): "original-byte-pin"}
    before = original.read_bytes()
    with pytest.raises(ValueError, match="output_overlaps_original"):
        render.render_preserved(origin=origin, output_root=external / "trial")
    assert not (external / "trial").exists()
    assert original.read_bytes() == before


@pytest.mark.parametrize("stage", ["CORE", "A", "B"])
@pytest.mark.parametrize("partition", [False, True])
def test_original_batch_and_subject_partition_read_same_semantic_row(tmp_path, stage, partition):
    ticker = "006400"
    semantic = dict(ticker=ticker, reason="보존된 근거")
    accepted = [semantic] if stage == "A" else {ticker: semantic}
    batch = dict(batch=10, subjects=[ticker], payload_sha256="request")
    folder = f"validated/{stage}/10"
    if partition:
        report = dict(contract="subject-output-validation-v1", stage=stage, batch=10,
            request_sha256="request", requested_subjects=[ticker], accepted_subjects=[ticker], rejected={})
        batch["subject_validation_sha256"] = digest(report)
        save(tmp_path, folder + "/subject-validation.json", report)
        folder += "/subjects/" + ticker
    save(tmp_path, folder + "/accepted.json", accepted)
    assert read_legacy_accepted_subject(tmp_path, stage=stage, batch=batch, ticker=ticker) == semantic


@pytest.mark.parametrize("change", ["rejected", "hash", "request", "subject"])
def test_partition_cannot_launder_rejection_or_wrong_scope(tmp_path, change):
    ticker = "006400"
    report = dict(contract="subject-output-validation-v1", stage="CORE", batch=1,
        request_sha256="request", requested_subjects=[ticker], accepted_subjects=[ticker], rejected={})
    batch = dict(batch=1, subjects=[ticker], payload_sha256="request", subject_validation_sha256=digest(report))
    if change == "rejected":
        report["rejected"][ticker] = {"classification": "SEMANTIC_REJECT"}
    elif change == "request":
        report["request_sha256"] = "other"
    elif change == "subject":
        report["accepted_subjects"] = []
    else:
        batch["subject_validation_sha256"] = "wrong"
    if change != "hash":
        batch["subject_validation_sha256"] = digest(report)
    save(tmp_path, "validated/CORE/1/subject-validation.json", report)
    save(tmp_path, "validated/CORE/1/subjects/006400/accepted.json", {ticker: {"reason": "not accepted"}})
    with pytest.raises(ValueError, match="legacy_subject_acceptance"):
        read_legacy_accepted_subject(tmp_path, stage="CORE", batch=batch, ticker=ticker)


def test_detail_calls_archived_reader_and_common_renderer_with_original_holder(tmp_path, monkeypatch):
    origin, record = fake_origin(tmp_path, monkeypatch, holder=True)
    record.update(holder_context={"original": "holder"}, stock_reference={"original": "stock"})
    request = {"request_sha256": "old-request"}
    auth, result, prepared = object(), {"original": "accepted"}, object()
    monkeypatch.setattr(render, "_b2", lambda reader, ticker: (request, auth, result))
    seen = []
    def legacy(root, **kwargs):
        assert kwargs["archived"] is True
        assert kwargs["request"] is request and kwargs["authorization"] is auth
        seen.append("legacy")
        return prepared
    def finish(plan, q, authorization, accepted, **kwargs):
        assert plan is prepared and q is request and authorization is auth and accepted is result
        assert kwargs["private_holder"] == (record["holder_context"], record["stock_reference"])
        seen.append("finish")
        return dict(message_id="006400", generation_id="original-analysis", text="새 순수 렌더", NO_SEND=True,
                    personal_holder={"text": "원본 문맥으로 표시"})
    monkeypatch.setattr(render, "legacy_render_context", legacy)
    monkeypatch.setattr(render, "finish_stock_message", finish)
    monkeypatch.setattr(render, "_guidance", lambda request: {"newly_added_model_guidance_applied": False})
    message, result = render._detail(record, render._Reader(record["consumer"]), "006400", include_summary=False)
    assert seen == ["legacy", "finish"]
    assert result["holder_status"] == "RENDERED_FROM_ORIGINAL_ACCEPTED_CONTEXT"
    assert message["telegram_parts"]


def _privacy_call(tmp_path, monkeypatch, helper, output):
    origin, record = fake_origin(tmp_path, monkeypatch)
    monkeypatch.setattr(render, "_detail", fake_detail)
    if helper == "render":
        return render.render_preserved(origin=origin, output_root=output)
    from app.services.quality_comparison_report import write_comparison_report
    save(record["consumer"], "terminal.json", dict(child_binding=record["child_binding"],
        messages=record["terminal"]["messages"]))
    return write_comparison_report(baseline_root=record["consumer"], candidate_root=record["consumer"],
                                    output_root=output, metadata={"mode": "RENDER"})


@pytest.mark.parametrize("helper", ["render", "report"])
@pytest.mark.parametrize("git_marker", ["directory", "worktree_file"])
def test_private_outputs_reject_unrelated_git_checkout(tmp_path, monkeypatch, helper, git_marker):
    repository = tmp_path / "unrelated-public-repository"
    repository.mkdir()
    if git_marker == "directory":
        (repository / ".git").mkdir()
    else:
        (repository / ".git").write_text("gitdir: /elsewhere/worktrees/review\n")
    output = repository / "reports" / "private-result"
    with pytest.raises(ValueError, match="output_inside_git_repository"):
        _privacy_call(tmp_path, monkeypatch, helper, output)
    assert not (repository / "reports").exists()


@pytest.mark.parametrize("helper", ["render", "report"])
def test_private_directory_and_file_modes_ignore_permissive_umask(tmp_path, monkeypatch, helper):
    parent = tmp_path / "private-parent"
    output = parent / "result"
    previous = os.umask(0)
    try:
        _privacy_call(tmp_path, monkeypatch, helper, output)
    finally:
        os.umask(previous)
    assert stat.S_IMODE(parent.stat().st_mode) == 0o700
    for path in [output, *output.rglob("*")]:
        assert stat.S_IMODE(path.stat().st_mode) == (0o700 if path.is_dir() else 0o600)
