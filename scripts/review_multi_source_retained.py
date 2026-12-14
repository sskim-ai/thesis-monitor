#!/usr/bin/env python3
"""Replay the fixed BG6 and KR8 retained packages without external execution.

From the candidate checkout, with its normal Python dependencies installed::

    python scripts/review_multi_source_retained.py \
        --retained-root /path/to/retained --output /path/to/audit/replay.json

``retained-root`` must contain the original extracted ``bg6`` and ``kr``
directories. The fixture paths below identify reviewed evidence, not production
selection rules. No other cohort (including holdout) is read. The optional
``--reference-audit-root`` defaults to the sibling ``audit`` directory and
compares the earlier provider_retained_readback.json and
retained_owner_acceptance_replay.json when present. Their earlier baseline
comparison is evidence only: this CLI does not load another checkout.

Requires the project's Python environment (notably Pydantic 2). If dependencies
are supplied in a separate directory, prepend that directory to PYTHONPATH.
Run from either candidate; source hashes in the result identify the code used.
The script disables bytecode writes and rejects socket/network work, process
launches, database opens, and writes under retained-root. It creates only the
requested JSON output, which must be outside retained-root. Original source,
requests, accepted outputs and receipts are never resealed or updated.

This checks direct-provider input availability, raw-field agreement and saved
semantic/accepted-output compatibility. It does not execute a model, establish
new model quality, promote a Source, render a report, or approve a price method.
Whole-view validation failures remain explicit even if the separately bound
provider helper and a legacy accepted-result replay pass. Exit 0 means these
offline checks completed without an unexpected failure, not Source acceptance.
"""

from __future__ import annotations

import argparse
from collections import Counter
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys


FIXTURES = {
    "bg6": {
        "manifest": "SHA256SUMS",
        "snapshot": "original/run/common/unified-snapshot-runs/"
        "mcp-f27f723fca7d5ae58de5c5a1151e8996c6c8-analysis/snapshots/"
        "5360989ae4dcf3cce8cef558fd3ef68c7c39c0eda637b7438b97e1b84b8e5818.json",
        "tickers": ("BG",),
    },
    "kr": {
        "manifest": "MANIFEST.sha256",
        "snapshot": "run/results/unified-snapshot-runs/local-kr-2026-12-11-consumer/"
        "snapshots/c93d94b4c1b38c2d5a8118aab4641883b3d95b42b52d14b29332c83fee40bc67.json",
        "tickers": ("000660", "003690", "005490", "005930", "010120", "012450", "047810", "086280"),
    },
}
REFERENCE_FILES = ("provider_retained_readback.json", "retained_owner_acceptance_replay.json")


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def file_hash(path):
    value = sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def read_json(path):
    return json.loads(path.read_bytes())


def offline_guard(retained_root):
    """Reject accidental external execution or changes to retained evidence."""
    def under_retained(path):
        return isinstance(path, (str, bytes, os.PathLike)) and Path(os.fsdecode(path)).resolve().is_relative_to(retained_root)

    def audit(event, args):
        if event.startswith("socket.") or event in {"subprocess.Popen", "os.system", "sqlite3.connect"}:
            raise RuntimeError("offline_replay_forbids_external_execution:" + event)
        if event == "open":
            path, mode, flags = args
            writing = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
                isinstance(flags, int) and bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)))
            if writing and under_retained(path):
                raise RuntimeError("offline_replay_forbids_retained_write")
        if event in {"os.remove", "os.rmdir", "os.mkdir", "os.rename", "os.link", "os.symlink", "os.truncate", "os.chmod", "os.utime"}:
            if any(under_retained(path) for path in args[:2]):
                raise RuntimeError("offline_replay_forbids_retained_mutation")
    sys.addaudithook(audit)


def inventory(directory):
    result = {}
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise ValueError("retained_symlink_not_supported:" + str(path.relative_to(directory)))
        if path.is_file():
            result[path.relative_to(directory).as_posix()] = file_hash(path)
    return result


def packaged_manifest(directory, name, actual):
    expected = {}
    for line in (directory / name).read_text().splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"([0-9a-f]{64}) [ *](.+)", line)
        if not match:
            raise ValueError("invalid_packaged_manifest_line")
        sha, relative = match.groups()
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts or relative in expected:
            raise ValueError("invalid_packaged_manifest_path")
        expected[relative] = sha
    mismatches = [relative for relative, sha in expected.items() if actual.get(relative) != sha]
    extra = sorted(set(actual) - set(expected) - {name})
    return dict(path=name, expected_count=len(expected), mismatches=sorted(mismatches),
                unlisted_files=extra, status="PASS" if not mismatches and not extra else "FAIL")


def verdict(function, *args):
    try:
        value = function(*args)
        return dict(status="PASS"), value
    except Exception as exc:
        # ValidationError's full string may contain the entire input. Retain
        # error codes only; never serialize response bodies or credentials.
        if hasattr(exc, "errors"):
            rows = exc.errors(include_input=False, include_url=False)
            messages = [row["msg"].removeprefix("Value error, ") for row in rows]
        else:
            messages = [str(exc)]
        return dict(status="FAIL", reason="; ".join(messages), error_type=type(exc).__name__), None


def numeric_equal(raw, projected):
    if isinstance(raw, bool):
        return False
    try:
        value = Decimal(str(raw).strip().replace(",", ""))
        return value.is_finite() and value == Decimal(str(projected))
    except (InvalidOperation, ValueError):
        return False


def receipt_diagnostics(view):
    scope = view.get("denominator_scope_receipt") or {}
    result = {}
    for name, row in (("denominator_scope_receipt", scope),
                      ("raw_source_projection", scope.get("raw_source_projection") or {})):
        if row:
            computed = digest({key: value for key, value in row.items() if key != "receipt_sha256"})
            result[name] = dict(stored=row.get("receipt_sha256"), computed=computed,
                                matches=row.get("receipt_sha256") == computed)
    return result


def dispatch_receipts(directory, raw_paths, hashes):
    """Show only existing custody metadata, not URLs, credentials or headers."""
    result = []
    safe = ("status", "raw_sha256", "source_sha256", "receipt_sha256", "retrieval_time",
            "started_at", "finished_at", "generation_id", "logical_request_id")
    parents = {Path(path).parent for path in raw_paths if "/receipts/" in path}
    for parent in sorted(parents):
        for path in sorted((directory / parent).glob("*.json")):
            row = read_json(path)
            relative = path.relative_to(directory).as_posix()
            result.append(dict(path=relative, file_sha256=hashes[relative],
                               **{key: row[key] for key in safe if key in row}))
    return result


def price_owner_metadata(value):
    if value is None:
        return None
    keys = ("contract", "ticker", "canonical_security_id", "currency", "availability",
            "adjustment_basis", "basis", "source_role", "price_role", "price_as_of", "target_session",
            "current_price", "selected_row", "selected_row_fingerprint", "raw_sha256", "source_receipt_sha256",
            "projection_sha256", "generation_id", "source_plan_sha256", "documentation_sha256",
            "supplement_generation_id", "supplement_requested_at", "supplement_source_sha256", "denial_reasons")
    return {key: deepcopy(value[key]) for key in keys if key in value}


def provider_readback(group, ticker, source, directory, hashes, modules):
    view = source["stocks"][ticker]["valuation_view"]
    stock = source["stocks"][ticker]
    reference = view.get("provider_reference_context")
    original_view, original_reference = digest(view), digest(reference)
    view_result, _ = verdict(modules["CurrentValuationView"].model_validate, view)

    def project():
        snapshots = [modules["ProviderNativeValuationSnapshot"].model_validate(row["native_snapshot"])
                     for row in view["metrics"] if row.get("native_snapshot") is not None
                     and row["native_snapshot"].get("metric") in {"PER", "PBR"}]
        return modules["provider_reported_value_inputs"](reference, snapshots,
            security_id=view["security_id"], currency=view["currency"], as_of=view["price_session"])

    helper_result, values = verdict(project)
    rows = list(values or ())
    raw_hash = (reference or {}).get("raw_sha256")
    raw_paths = sorted(path for path, sha in hashes.items() if sha == raw_hash and path.endswith(".body"))
    comparisons = []
    if raw_paths:
        payload = read_json(directory / raw_paths[0])
        metrics = payload.get("metric", {}) if reference["provider"] == "finnhub" else payload
        comparisons = [dict(field=row["field"], raw_value=metrics.get(row["field"]),
                            projected_value=row["value"], equal=numeric_equal(metrics.get(row["field"]), row["value"]))
                       for row in rows]
    security = stock.get("preopen_source", {}).get("security") or {}
    regular = (stock.get("current_price_state") or {}).get("numeric_owner")
    packet_rows = stock.get("packet", {}).get("stocks", ())
    price_comparison = next((row.get("independent_price_basis_comparison") for row in packet_rows
                             if row.get("independent_price_basis_comparison")), None)
    regular_raw = (regular or {}).get("raw_sha256") or []
    regular_raw = [regular_raw] if isinstance(regular_raw, str) else regular_raw
    native = next((row["native_snapshot"] for row in view["metrics"] if row.get("native_snapshot")), {})
    return dict(group=group, ticker=ticker, view_pointer=f"/collection/monitoring_input/stocks/{ticker}/valuation_view",
        view_sha256_before=original_view, view_sha256_after=digest(view),
        provider_reference_sha256_before=original_reference, provider_reference_sha256_after=digest(reference),
        whole_view_validation=view_result, whole_view_receipt_diagnostics=receipt_diagnostics(view),
        provider_helper_validation=helper_result, provider_rows=rows,
        raw_provider_sha256=raw_hash, raw_provider_paths=raw_paths, raw_field_comparison=comparisons,
        dispatch_receipts=dispatch_receipts(directory, raw_paths, hashes),
        native_source_receipt_sha256=(reference or {}).get("source_receipt_sha256"),
        native_identity_status=native.get("security_identity_receipt", {}).get("status"),
        security_view_sha256=view.get("security_sha256"),
        security={key: security.get(key) for key in ("ticker", "company_name", "canonical_security_id",
            "security_type", "share_class", "identity_provider", "identity_quality")},
        price={key: view.get(key) for key in ("price", "price_basis", "price_session", "currency",
            "price_context_sha256", "unadjusted_price_binding")},
        completed_session_current_price=price_owner_metadata(stock.get("completed_session_current_price")),
        completed_session_current_price_sha256=digest(stock.get("completed_session_current_price")),
        separate_regular_close_owner=price_owner_metadata(regular),
        separate_regular_close_owner_sha256=digest(regular),
        separate_regular_close_raw=[dict(sha256=sha, matching_retained_paths=sorted(
            path for path, value in hashes.items() if value == sha and path.endswith(".body"))) for sha in regular_raw],
        independent_price_basis_comparison=deepcopy(price_comparison),
        direct_comparison_from_existing_view=("UNPROVEN_ADJUSTED_BASIS" if view.get("price_basis") == "adjusted_close"
                                             and not view.get("unadjusted_price_binding") else "NOT_ASSESSED"))


def acceptance_replay(group, ticker, run_directory, group_directory, modules):
    request_path = run_directory / "investment_decision" / ticker / "derived-request.json"
    accepted_path = request_path.with_name("accepted.json")
    request, accepted = read_json(request_path), read_json(accepted_path)
    before = (digest(request), digest(accepted))
    method_result, _ = verdict(modules["owner"].verify_semantic, request["semantic_input"])
    accepted_result, accepted_verdict = verdict(modules["b2"].verify_accepted_output, accepted, request)
    return dict(group=group, ticker=ticker,
        request_path=request_path.relative_to(group_directory).as_posix(), request_sha256=file_hash(request_path),
        accepted_path=accepted_path.relative_to(group_directory).as_posix(), accepted_sha256=file_hash(accepted_path),
        method_semantic=method_result, full_b2_accepted_validation=accepted_verdict or accepted_result,
        request_unchanged=before[0] == digest(request), accepted_unchanged=before[1] == digest(accepted),
        model_judgment_observed=False, economic_correctness_proven=False)


def compare_reference(directory, provider_rows, accepted_rows, groups):
    report = {}
    for filename in REFERENCE_FILES:
        path = directory / filename
        if not path.is_file():
            report[filename] = dict(status="NOT_PROVIDED")
            continue
        reference = read_json(path)
        old = {(row["group"], row["ticker"]): row for row in reference["rows"]}
        current = provider_rows if filename.startswith("provider_") else accepted_rows
        comparisons = []
        for row in current:
            key = row["group"], row["ticker"]
            prior = old.get(key)
            if prior is None:
                comparisons.append(dict(group=key[0], ticker=key[1], matches=False, reason="MISSING_REFERENCE_ROW"))
                continue
            if filename.startswith("provider_"):
                checks = dict(provider_rows=row["provider_rows"] == prior["provider_rows"],
                    view_hash=row["view_sha256_before"] == prior["view_sha256_before"],
                    provider_reference_hash=row["provider_reference_sha256_before"] == prior["provider_reference_sha256_before"],
                    whole_view_status=row["whole_view_validation"]["status"] == prior["whole_view_validation"]["status"],
                    whole_view_reason=row["whole_view_validation"].get("reason") == prior["whole_view_validation"].get("reason"),
                    all_files_hash=groups[key[0]]["all_files_manifest_sha256_before"] == reference["groups"][key[0]]["all_files_manifest_sha256_before"])
            else:
                checks = dict(request_hash=row["request_sha256"] == prior["request_sha256"],
                    accepted_hash=row["accepted_sha256"] == prior["accepted_sha256"],
                    semantic_status=row["method_semantic"]["status"] == prior["method_semantic"],
                    accepted_verdict=row["full_b2_accepted_validation"] == prior["full_b2_accepted_validation"])
            comparisons.append(dict(group=key[0], ticker=key[1], matches=all(checks.values()), checks=checks))
        exact_scope = set(old) == {(row["group"], row["ticker"]) for row in current}
        report[filename] = dict(status="PASS" if exact_scope and all(row["matches"] for row in comparisons) else "FAIL",
            file_sha256=file_hash(path), exact_row_scope=exact_scope, rows=comparisons,
            earlier_baseline_checkout_reexecuted=False)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--retained-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reference-audit-root", type=Path)
    args = parser.parse_args(argv)
    retained_root, output = args.retained_root.resolve(), args.output.resolve()
    if not retained_root.is_dir() or output.is_relative_to(retained_root):
        parser.error("retained-root must exist and output must be outside it")
    reference_root = (args.reference_audit_root or retained_root.parent / "audit").resolve()
    if any(output == reference_root / name for name in REFERENCE_FILES):
        parser.error("output must not replace a reference audit")
    sys.dont_write_bytecode = True
    offline_guard(retained_root)
    repo = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(repo))
    from app.services.current_fresh_valuation import CurrentValuationView
    from app.services.provider_native_valuation_snapshot import ProviderNativeValuationSnapshot, provider_reported_value_inputs
    from app.services import valuation_method_owner as owner, new_buyer_request_owner as b2
    modules = dict(CurrentValuationView=CurrentValuationView,
        ProviderNativeValuationSnapshot=ProviderNativeValuationSnapshot,
        provider_reported_value_inputs=provider_reported_value_inputs, owner=owner, b2=b2)
    code_paths = ("scripts/review_multi_source_retained.py", "app/services/provider_native_valuation_snapshot.py",
                  "app/services/valuation_method_owner.py", "app/services/valuation_method_scenarios.py",
                  "app/services/new_buyer_request_owner.py", "app/services/current_fresh_valuation.py")
    result = dict(contract="multi-source-retained-review-v1", purpose="OFFLINE_RETAINED_INPUT_AND_ACCEPTED_COMPATIBILITY",
        scope=dict(groups=list(FIXTURES), holdout_financial_data_read=False, new_provider_requests=0, model_calls=0,
            accepted_result_modifications=0, source_promotion=False, price_rebinding_performed=False),
        code_sha256={path: file_hash(repo / path) for path in code_paths}, groups={}, provider_rows=[], acceptance_rows=[],
        limitations=["Provider-helper PASS is input availability only; whole-view failures are never waived.",
            "Stored accepted replay does not establish the quality of a new model response.",
            "A separate regular-close owner is recorded; adjusted/regular equivalence is not inferred.",
            "Missing fiscal dates and unknown Kiwoom periods remain explicit.",
            "Earlier baseline comparison is referenced evidence; another checkout is not executed."])
    for group, spec in FIXTURES.items():
        directory = retained_root / group
        if not directory.is_dir() or directory.is_symlink():
            raise ValueError("retained_fixture_group_missing_or_symlink:" + group)
        before = inventory(directory)
        snapshot_path = directory / spec["snapshot"]
        snapshot = read_json(snapshot_path)
        source = snapshot["collection"]["monitoring_input"]
        if set(source["stocks"]) != set(spec["tickers"]):
            raise ValueError("retained_fixture_ticker_scope_changed:" + group)
        source_before = digest(source)
        result["groups"][group] = dict(file_count=len(before),
            all_files_manifest_sha256_before=digest(before),
            packaged_manifest=packaged_manifest(directory, spec["manifest"], before),
            source_snapshot=spec["snapshot"], source_snapshot_file_sha256=before[spec["snapshot"]],
            source_snapshot_canonical_sha256=digest(snapshot), whole_source_sha256_before=source_before)
        for ticker in spec["tickers"]:
            result["provider_rows"].append(provider_readback(group, ticker, source, directory, before, modules))
            result["acceptance_rows"].append(acceptance_replay(group, ticker, snapshot_path.parent.parent, directory, modules))
        after = inventory(directory)
        changed = sorted(path for path in set(before) | set(after) if before.get(path) != after.get(path))
        result["groups"][group].update(all_files_manifest_sha256_after=digest(after), changed_files=changed,
            whole_source_sha256_after=digest(source), all_retained_files_unchanged=not changed and source_before == digest(source))
    result["reference_comparison"] = compare_reference(reference_root, result["provider_rows"], result["acceptance_rows"], result["groups"])
    providers, accepted = result["provider_rows"], result["acceptance_rows"]
    failures = []
    for group, row in result["groups"].items():
        if row["packaged_manifest"]["status"] != "PASS" or not row["all_retained_files_unchanged"]:
            failures.append(group + ":retained_integrity")
    for row in providers:
        if (row["provider_helper_validation"]["status"] != "PASS" or not row["provider_rows"]
                or len(row["raw_field_comparison"]) != len(row["provider_rows"])
                or not all(value["equal"] for value in row["raw_field_comparison"])
                or row["view_sha256_before"] != row["view_sha256_after"]
                or row["provider_reference_sha256_before"] != row["provider_reference_sha256_after"]):
            failures.append(row["group"] + ":" + row["ticker"] + ":provider_readback")
    for row in accepted:
        if (row["method_semantic"]["status"] != "PASS" or row["full_b2_accepted_validation"]["status"] != "PASS"
                or not row["request_unchanged"] or not row["accepted_unchanged"]):
            failures.append(row["group"] + ":" + row["ticker"] + ":accepted_replay")
    failures.extend(name + ":reference_mismatch" for name, row in result["reference_comparison"].items() if row["status"] == "FAIL")
    result["summary"] = dict(securities=len(providers), direct_rows=sum(len(row["provider_rows"]) for row in providers),
        scenario_use_counts=dict(Counter(value["scenario_use"] for row in providers for value in row["provider_rows"])),
        helper_pass_securities=sum(row["provider_helper_validation"]["status"] == "PASS" for row in providers),
        raw_field_match_count=sum(value["equal"] for row in providers for value in row["raw_field_comparison"]),
        whole_view_pass_securities=sum(row["whole_view_validation"]["status"] == "PASS" for row in providers),
        whole_view_failures=[row["ticker"] for row in providers if row["whole_view_validation"]["status"] != "PASS"],
        semantic_pass_securities=sum(row["method_semantic"]["status"] == "PASS" for row in accepted),
        accepted_pass_securities=sum(row["full_b2_accepted_validation"]["status"] == "PASS" for row in accepted),
        unchanged_retained_files=sum(row["file_count"] for row in result["groups"].values() if row["all_retained_files_unchanged"]),
        all_retained_files_unchanged=all(row["all_retained_files_unchanged"] for row in result["groups"].values()),
        unexpected_failures=failures, status="FAIL" if failures else "PASS_WITH_EXPLICIT_WHOLE_VIEW_LIMITATIONS")
    result["report_sha256"] = digest(result)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    print(json.dumps(result["summary"], ensure_ascii=False, sort_keys=True))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
