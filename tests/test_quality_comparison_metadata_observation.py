"""Compare real invocation evidence without promoting labels or identity hashes."""
from pathlib import Path

import pytest

from app.services.quality_comparison_report import write_comparison_report
from tests.test_quality_comparison_report import roots, save, terminal, tree_hashes


def _attempt(run, runtime, invocation, *, model="gpt-6.1-sol", effort="high", ordinal=1):
    save(run, f"core/model-1/attempt-{ordinal}/receipt.json", {
        "classification": "ACCEPTED",
        "execution_observation": {
            "invocation": invocation, "cli_started": True,
            "prompt_sha256": "prompt-" + invocation,
            "schema_sha256": "schema-" + invocation,
        },
    })
    save(runtime, invocation + "/market-cli-dispatch.json", {"model": model, "effort": effort})
    save(runtime, invocation + "/market-cli-exit.json", {"process_started": True})
    save(runtime, invocation + "/transport-receipt.json", {
        "transport": {"request_id": invocation, "prompt_sha256": "prompt-" + invocation,
            "schema_sha256": "schema-" + invocation,
            "execution_policy": {"model": model, "effort": effort}},
    })


def _report(old, new, output, old_runtime=None, new_runtime=None, **metadata):
    return write_comparison_report(baseline_root=old, candidate_root=new, output_root=output,
        metadata={"mode": "FULL", **metadata}, baseline_model_runtime_root=old_runtime,
        candidate_model_runtime_root=new_runtime)


def _axis(report, name):
    return next(row for row in report["comparison_limits"] if row["axis"] == name)


def test_profile_or_placeholder_metadata_never_counts_as_model_change(tmp_path):
    old, new, output = roots(tmp_path)
    terminal(old)
    terminal(new)
    report = _report(old, new, output, baseline_model="PRESERVED_PER_CALL_RECEIPTS",
                     candidate_model="SOL_62_HIGH_EXECUTION_V1")
    assert _axis(report, "model")["state"] == "UNOBSERVED"
    assert report["model_observations"]["candidate"]["provider_resolved_model"] == "UNOBSERVED"
    assert not report["actual_live_execution_verified_by_report"]


@pytest.mark.parametrize("new_model,new_effort,expected", [
    ("gpt-6.1-sol", "high", "SAME"),
    ("gpt-6.2-sol", "high", "CHANGED"),
    ("gpt-6.1-sol", "xhigh", "CHANGED"),
])
def test_actual_requested_model_and_effort_compare_with_scoped_artifacts(
        tmp_path, new_model, new_effort, expected):
    old, new, output = roots(tmp_path)
    old_runtime, new_runtime = tmp_path / "old-runtime", tmp_path / "new-runtime"
    for root in (old, new):
        terminal(root)
    _attempt(old, old_runtime, "old-call")
    _attempt(new, new_runtime, "new-call", model=new_model, effort=new_effort)
    save(new_runtime, "unrelated/market-cli-dispatch.json", {"model": "different", "effort": "low"})
    before = [tree_hashes(root) for root in (old, new, old_runtime, new_runtime)]
    report = _report(old, new, output, old_runtime, new_runtime,
                     baseline_model="PRESERVED_PER_CALL_RECEIPTS", candidate_model="DECLARED_PROFILE")
    assert _axis(report, "model")["state"] == expected
    assert report["model_observations"]["candidate"]["identities"] == [dict(model=new_model, effort=new_effort)]
    assert all("unrelated" not in item["relative_path"] for item in report["model_runtime_artifacts"]["candidate"])
    assert not report["model_observations"]["candidate"]["inference_success_proven"]
    assert before == [tree_hashes(root) for root in (old, new, old_runtime, new_runtime)]


def test_missing_or_partial_runtime_evidence_stays_unobserved(tmp_path):
    old, new, output = roots(tmp_path)
    old_runtime, new_runtime = tmp_path / "old-runtime", tmp_path / "new-runtime"
    terminal(old)
    terminal(new)
    _attempt(old, old_runtime, "old-call")
    _attempt(new, new_runtime, "new-call")
    save(new, "core/model-2/attempt-1/receipt.json", {
        "execution_observation": {"invocation": "missing-call", "cli_started": True},
    })
    report = _report(old, new, output, old_runtime, new_runtime)
    assert _axis(report, "model")["state"] == "UNOBSERVED"
    assert report["model_observations"]["candidate"]["state"] == "PARTIAL"
    assert report["model_observations"]["candidate"]["missing_invocations"] == ["missing-call"]


def test_dispatch_transport_disagreement_not_reported_as_model_pass(tmp_path):
    old, new, output = roots(tmp_path)
    old_runtime, new_runtime = tmp_path / "old-runtime", tmp_path / "new-runtime"
    terminal(old)
    terminal(new)
    _attempt(old, old_runtime, "old-call")
    _attempt(new, new_runtime, "new-call")
    save(new_runtime, "new-call/market-cli-dispatch.json", {"model": "gpt-6.2-sol", "effort": "high"})
    report = _report(old, new, output, old_runtime, new_runtime)
    assert _axis(report, "model")["state"] == "UNOBSERVED"
    observation = report["model_observations"]["candidate"]
    assert observation["state"] == "INCONSISTENT"
    assert observation["conflicts"] == [dict(invocation="new-call", fields=["model"])]


def test_binding_hashes_do_not_claim_changed_financial_content_or_subjects(tmp_path):
    old, new, output = roots(tmp_path)
    for root, identity in ((old, "old-binding"), (new, "new-binding")):
        save(root, "terminal.json", {"status": "RENDER_VERIFIED_NO_SEND", "messages": [],
            "child_binding": {"market": "kr", "cutoff": "2026-12-10T07:04:05+00:00",
                "source_generation": "preserved-source", "consumed_source_sha256": identity,
                "source_relationship_sha256": identity, "cohort_sha256": identity,
                "message_ids": ["005930", "MARKET_KR", "SUMMARY_KR", "047810"]}})
    report = _report(old, new, output, original_bytes_unchanged=True,
                     original_source_sha256="preserved-content")
    for field in ("consumed_source_sha256", "source_relationship_sha256", "cohort_sha256"):
        assert _axis(report, field)["state"] == "IDENTITY_CHANGED"
    assert _axis(report, "cutoff")["state"] == "SAME"
    assert _axis(report, "cohort_subjects")["state"] == "SAME"
    assert _axis(report, "preserved_source_content")["state"] == "NOT_INDEPENDENTLY_VERIFIED"
    assert _axis(report, "preserved_source_content")["executor_reported_unchanged"] is True


def test_explicit_runtime_overlap_and_symlink_still_protected(tmp_path):
    old, new, _ = roots(tmp_path)
    terminal(old)
    terminal(new)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    with pytest.raises(ValueError, match="output_overlaps_input"):
        _report(old, new, runtime / "comparison", runtime)
    link = tmp_path / "runtime-link"
    link.symlink_to(runtime, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        _report(old, new, tmp_path / "comparison", link)

