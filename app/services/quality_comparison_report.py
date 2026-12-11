"""Read-only, subject-based comparison of preserved and isolated run artifacts.

This module never dispatches, validates an old transport authority for reuse, or
re-renders an analysis. A changed answer is not an improvement score. The report
keeps complete semantic diffs and original artifact references for human review.
"""
from __future__ import annotations

from collections import Counter
import difflib
import hashlib
import json
import os
from pathlib import Path
from typing import Any


LEGACY_STAGES = ("market", "core", "a", "b", "b2", "validate", "render")
INTEGRATED_STAGES = ("market", "business_core", "investment_decision", "validate", "render")
STAGES = (*LEGACY_STAGES[:5], *INTEGRATED_STAGES[1:3], *LEGACY_STAGES[5:])
EXECUTION_KINDS = {
    "LIVE_MODEL", "SYNTHETIC", "OFFLINE_RENDER", "READ_ONLY_COMPARISON",
}
_BINDING_FIELDS = (
    "market", "assessment_date", "cutoff", "effective_at", "source_generation",
    "consumed_source_sha256", "source_relationship_sha256", "cohort_sha256",
    "summary_presentation_version", "limitation_subjects",
    "analysis_topology",
)
_REVIEW_TOPICS = [
    "사업 관측·추정·미확인과 경쟁력의 손익·투자 회수 연결",
    "영업이익·세금·귀속 이익·현금흐름의 연결과 정상화 이익 근거",
    "경제적 WAIT의 근거 부족·가격 부담 구분과 해소 조건",
    "방법별 입력 미확보·미제안·검증 제외·선택 보류의 구분",
    "동일 가격 기준의 장애물·목표·무효화·혼잡 구조와 대안 선택 이유",
    "보유 지속·추가 노출·선제 축소·방어적 축소의 앞으로의 보상 비교",
    "중대 위험과 반대 근거가 최종 문안까지 보존되는지",
]


def _error(reason: str) -> ValueError:
    return ValueError("quality_comparison_report_" + reason)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"


def _digest(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _safe_path(path: Path) -> Path:
    """Do not resolve away symlinks or '..' before checking them."""
    path = Path(path).expanduser()
    if ".." in path.parts:
        raise _error("parent_traversal")
    path = Path(os.path.abspath(path))
    for item in (*reversed(path.parents), path):
        if item.is_symlink():
            raise _error("symlink:" + str(item))
    return path


def _private_output_path(path: Path) -> Path:
    """Private analysis artifacts must never be written under a Git checkout."""
    path = _safe_path(path)
    if ".git" in path.parts or any((parent / ".git").exists() or (parent / ".git").is_symlink()
                                    for parent in (path, *path.parents)):
        raise _error("output_inside_git_repository")
    return path


def _preserved_run_roots(root: Path) -> tuple[Path, ...]:
    """Discover actual sealed run ancestors without treating any parent as one.

    A consumer directory is nested below its Source. Comparing that directory
    must also protect its sibling Source files. Ordinary quality output parents
    have no original collection seal/frozen plan pair and remain available.
    """
    roots = []
    for parent in (root, *root.parents):
        seal = parent / "source-seal.json"
        plan = parent / "source" / "production-frozen-source-plan.json"
        if seal.is_file() and plan.is_file():
            _safe_path(seal)
            _safe_path(plan)
            roots.append(parent)
    return tuple(roots)


def _private_mkdir(path: Path) -> None:
    """Create only missing directories; never chmod a pre-existing ancestor."""
    path = _private_output_path(path)
    if path.exists():
        if not path.is_dir():
            raise _error("output_parent_not_directory")
        return
    _private_mkdir(path.parent)
    path.mkdir(mode=0o700, exist_ok=False)
    path.chmod(0o700)


def _write_private_files(output: Path, files: dict[str, str]) -> None:
    """Exclusive 0700/0600 artifact creation, independent of caller umask."""
    output = _private_output_path(output)
    if output.exists():
        raise _error("output_exists")
    _private_mkdir(output.parent)
    _private_output_path(output)
    output.mkdir(mode=0o700, exist_ok=False)
    output.chmod(0o700)
    for relative, content in files.items():
        target = _private_output_path(output / relative)
        if not target.is_relative_to(output):
            raise _error("output_file_escape")
        _private_mkdir(target.parent)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(target, flags, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
                descriptor = None
                handle.write(content)
        finally:
            if descriptor is not None:
                os.close(descriptor)


class _Reader:
    def __init__(self, root: Path):
        self.root = _safe_path(root)
        if not self.root.is_dir():
            raise _error("input_root_missing:" + str(self.root))
        self.inventory: dict[str, dict[str, Any]] = {}

    def _path(self, relative: str) -> Path:
        result = _safe_path(self.root / relative)
        if not result.is_relative_to(self.root):
            raise _error("input_path_escape")
        return result

    def observe(self, relative: str, *, parse: bool = False) -> Any:
        path = self._path(relative)
        if not path.exists():
            return None
        if not path.is_file():
            raise _error("input_not_file:" + relative)
        before = path.stat()
        data = path.read_bytes()
        after = path.stat()
        if (before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_ino, after.st_size, after.st_mtime_ns
        ):
            raise _error("input_changed_during_read:" + relative)
        row = dict(relative_path=relative, bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
        if relative in self.inventory and self.inventory[relative] != row:
            raise _error("input_changed_during_read:" + relative)
        self.inventory[relative] = row
        if not parse:
            return row
        try:
            return json.loads(data)
        except (ValueError, UnicodeDecodeError) as exc:
            raise _error("invalid_json:" + relative) from exc

    def json(self, relative: str) -> Any:
        return self.observe(relative, parse=True)

    def artifact(self, relative: str) -> dict[str, Any] | None:
        return self.observe(relative)

    def unchanged(self) -> None:
        for relative, row in list(self.inventory.items()):
            observed = self.observe(relative)
            if observed != row:
                raise _error("input_changed:" + relative)


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _safe_subject(value: Any) -> str:
    if not isinstance(value, str) or not value or any(c in value for c in ("/", "\\", "\x00")):
        raise _error("invalid_subject")
    if value in (".", ".."):
        raise _error("invalid_subject")
    return value


def _attempt_artifacts(reader: _Reader, stage: str) -> list[dict[str, Any]]:
    """Hash local input/response/receipts without following runtime references."""
    directory = reader._path(stage)
    if not directory.exists():
        return []
    paths = set()
    if stage in ("b2", "investment_decision"):
        patterns = ("*/request.json", "*/accepted.json", "*/attempt-*/*")
    else:
        patterns = ("model-*/attempt-*/*", "model-*/retained-*")
    for pattern in patterns:
        for path in directory.glob(pattern):
            checked = _safe_path(path)
            if checked.is_file():
                paths.add(checked.relative_to(reader.root).as_posix())
    return [reader.artifact(path) for path in sorted(paths)]


def _read_run(reader: _Reader) -> dict[str, Any]:
    terminal = _mapping(reader.json("terminal.json"))
    binding = _mapping(terminal.get("child_binding"))
    stages = {}
    for stage in STAGES:
        reader.artifact(stage + "/request.json")
        response = reader.json(stage + "/response.json")
        if response is not None and not isinstance(response, dict):
            raise _error("invalid_stage_response:" + stage)
        stages[stage] = response
    # Partial stage trials may have no terminal. The stage request is the same
    # consumer contract and can carry the scope without pretending it completed.
    if not binding:
        for stage in STAGES:
            request = reader.json(stage + "/request.json")
            if isinstance(request, dict):
                binding = _mapping(request.get("child_binding")) or _mapping(request.get("binding"))
                if not binding and request.get("market"):
                    binding = {k: request[k] for k in _BINDING_FIELDS if k in request}
                if binding:
                    break
    market = str(binding.get("market", "UNKNOWN")).lower()
    if market == "unknown":
        market_rows = _mapping(stages.get("market")).get("output", {}).get("rows", [])
        if isinstance(market_rows, list) and market_rows:
            market = str(_mapping(market_rows[0]).get("output", {}).get("market", "UNKNOWN")).lower()
    limited = set(binding.get("limitation_subjects") or [])
    b2_output = _mapping(_mapping(stages.get("b2")).get("output"))
    limited.update(_mapping(b2_output.get("limitation_decisions")))
    integrated_output = _mapping(_mapping(stages.get("investment_decision")).get("output"))
    limited.update(_mapping(integrated_output.get("limitation_decisions")))
    integrated = (binding.get("analysis_topology") == "INTEGRATED_ANALYSIS_V1"
                  or stages.get("business_core") is not None or stages.get("investment_decision") is not None)
    if integrated and any(stages.get(s) is not None for s in ("core", "a", "b", "b2")):
        raise _error("mixed_model_topology_artifacts")
    records: dict[tuple[str, str, str], dict[str, Any]] = {}

    def put(stage: str, ticker: str, semantic: Any, provenance: dict[str, Any], *, kind="ORDINARY"):
        key = (market, _safe_subject(ticker), stage)
        if key in records:
            raise _error("duplicate_subject_stage:" + ":".join(key))
        records[key] = dict(semantic=semantic, provenance=provenance, kind=kind)

    for stage in STAGES:
        response = _mapping(stages[stage])
        output = _mapping(response.get("output"))
        origin = dict(response_path=stage + "/response.json", stage_status=response.get("status"))
        if stage in ("market", "core", "a", "b"):
            rows = output.get("rows", [])
            if not isinstance(rows, list):
                raise _error("stage_rows_not_list:" + stage)
            field = {"core": "cores", "a": "classifications", "b": "decisions"}.get(stage)
            for row in rows:
                if not isinstance(row, dict):
                    raise _error("invalid_stage_row:" + stage)
                payload = _mapping(row.get("output"))
                provenance = origin | {k: row[k] for k in (
                    "batch", "subjects", "payload_sha256", "raw_sha256", "wire_projection_sha256",
                    "subject_validation_sha256", "response_form_failure",
                ) if k in row}
                if stage == "market":
                    put(stage, "@market", payload, provenance)
                else:
                    for ticker, value in _mapping(payload.get(field)).items():
                        put(stage, ticker, value, provenance)
                    for ticker, value in _mapping(payload.get("limits")).items():
                        limited.add(ticker)
                        put(stage, ticker, value, provenance, kind="LIMITED")
        elif stage == "business_core":
            for ticker, view in _mapping(output.get("derived_views")).items():
                for role, field in (("core", "core"), ("a", "classification")):
                    put(role, ticker, _mapping(view).get(field), origin | dict(
                        actual_model_stage="BUSINESS_CORE", derived_view=True,
                        separate_model_call=False, source_field="derived_views/"+ticker+"/"+field))
            for row in output.get("rows", []):
                for ticker, value in _mapping(_mapping(row.get("output")).get("limits")).items():
                    limited.add(ticker)
                    for role in ("core", "a"):
                        put(role, ticker, value, origin | dict(actual_model_stage="BUSINESS_CORE",
                            derived_view=True, separate_model_call=False), kind="LIMITED")
        elif stage == "investment_decision":
            for ticker, value in _mapping(output.get("derived_company_decisions")).items():
                put("b", ticker, value, origin | dict(actual_model_stage="INVESTMENT_DECISION",
                    derived_view=True, separate_model_call=False))
            for ticker, row in _mapping(output.get("rows")).items():
                result = _mapping(_mapping(row).get("result"))
                if not result or result.get("execution_origin") != "INTEGRATED_ANALYSIS_V1":
                    raise _error("integrated_derived_result_missing:" + ticker)
                accepted_path = "investment_decision/" + _safe_subject(ticker) + "/accepted.json"
                accepted = reader.json(accepted_path)
                if accepted is not None and accepted != result:
                    raise _error("integrated_accepted_response_disagrees:" + ticker)
                put("b2", ticker, result.get("output"), origin | dict(
                    actual_model_stage="INVESTMENT_DECISION", derived_view=True, separate_model_call=False,
                    accepted_path=accepted_path if accepted is not None else None,
                    request_sha256=result.get("request_sha256"), output_sha256=result.get("output_sha256"),
                    integrated_execution=result.get("integrated_execution")))
        elif stage == "b2":
            rows = output.get("rows", {})
            if not isinstance(rows, dict):
                raise _error("b2_rows_not_mapping")
            for ticker, row in rows.items():
                result = _mapping(_mapping(row).get("result"))
                if not result:
                    raise _error("b2_result_missing:" + ticker)
                accepted_path = "b2/" + _safe_subject(ticker) + "/accepted.json"
                accepted = reader.json(accepted_path)
                if accepted is not None and accepted != result:
                    raise _error("b2_accepted_response_disagrees:" + ticker)
                put(stage, ticker, result.get("output"), origin | dict(
                    accepted_path=accepted_path if accepted is not None else None,
                    accepted_status=result.get("status"),
                    request_sha256=result.get("request_sha256"),
                    output_sha256=result.get("output_sha256"),
                    wire_output_sha256=result.get("wire_output_sha256"),
                ))
            # A stopped trial can have accepted subjects but no aggregate response.
            b2_dir = reader._path("b2")
            if b2_dir.exists():
                for path in sorted(b2_dir.glob("*/accepted.json")):
                    ticker = _safe_subject(path.parent.name)
                    if (market, ticker, stage) in records:
                        continue
                    relative = path.relative_to(reader.root).as_posix()
                    accepted = _mapping(reader.json(relative))
                    put(stage, ticker, accepted.get("output"), origin | dict(
                        accepted_path=relative, accepted_status=accepted.get("status"),
                        request_sha256=accepted.get("request_sha256"),
                        output_sha256=accepted.get("output_sha256"),
                        wire_output_sha256=accepted.get("wire_output_sha256"),
                        aggregate_response_absent=not bool(response),
                    ))
            for ticker, decision in _mapping(output.get("limitation_decisions")).items():
                if (market, ticker, stage) not in records:
                    put(stage, ticker, decision, origin, kind="LIMITED")
        elif stage == "validate" and response:
            put(stage, "@run", {k: output[k] for k in ("status", "message_count") if k in output}, origin)

    # These are explicit limited lanes, not invented normal-model acceptance.
    for ticker in sorted(limited):
        for stage in ("b", "b2"):
            if (market, ticker, stage) not in records:
                put(stage, ticker, None, dict(limitation_source="preserved_run_binding_or_stage"),
                    kind="LIMITED_NO_ORDINARY_MODEL_OUTPUT")

    render = _mapping(_mapping(stages["render"]).get("output"))
    messages = terminal.get("messages") if isinstance(terminal.get("messages"), list) else render.get("messages", [])
    if not isinstance(messages, list):
        raise _error("messages_not_list")
    for message in messages:
        if not isinstance(message, dict) or not isinstance(message.get("message_id"), str):
            raise _error("invalid_message")
        ticker = message["message_id"]
        # Keep complete business and holder content, but compare volatile execution
        # bindings in provenance, not as false semantic changes.
        semantic = {k: v for k, v in message.items() if k not in (
            "generation_id", "plan_sha256", "snapshot_sha256", "content_sha256",
            "summary_binding", "telegram_parts", "message_id",
        )}
        summary = _mapping(semantic.get("summary_row"))
        if summary:
            semantic["summary_row"] = {k: v for k, v in summary.items() if k != "plan_sha256"}
        put("render", ticker, semantic, dict(
            message_id=ticker, text_sha256=hashlib.sha256(str(message.get("text", "")).encode("utf-8")).hexdigest(),
            content_sha256=message.get("content_sha256"), NO_SEND=message.get("NO_SEND"),
            transport_parts=len(message.get("telegram_parts") or []),
        ))
    actual_stages = INTEGRATED_STAGES if integrated else LEGACY_STAGES
    attempts = {stage: _attempt_artifacts(reader, stage) for stage in actual_stages[:-2]}
    # Only these preserved stage receipts select physical invocations. A runtime
    # directory may contain other runs, so never infer scope from a broad scan.
    model_attempts = {}
    unscoped_attempts = 0
    for artifacts in attempts.values():
        for artifact in artifacts:
            if not artifact["relative_path"].endswith("/receipt.json"):
                continue
            receipt = _mapping(reader.json(artifact["relative_path"]))
            observation = _mapping(receipt.get("execution_observation"))
            invocation = observation.get("invocation")
            if not isinstance(invocation, str) or not invocation:
                unscoped_attempts += 1
                continue
            invocation = _safe_subject(invocation)
            model_attempts[invocation] = dict(
                invocation=invocation, cli_started=observation.get("cli_started"),
                request_sha256=observation.get("request_sha256"),
                prompt_sha256=observation.get("prompt_sha256"),
                schema_sha256=observation.get("schema_sha256"),
                stage_receipt=artifact["relative_path"],
            )
    return dict(terminal=terminal, binding=binding, market=market, records=records,
                stages=stages, actual_stages=actual_stages, limited=sorted(limited), attempts=attempts,
                model_attempts=model_attempts, unscoped_attempts=unscoped_attempts,
                messages=messages, logical_views_are_separate_model_calls=not integrated)


def _integrated_progress(run, reader, runtime_reader):
    """Partial acceptance is observed from per-attempt evidence, not a stage PASS."""
    if run['logical_views_are_separate_model_calls']:
        return None
    binding = run['binding']
    subjects = {t for t in binding.get('message_ids', ())
                if not t.startswith(('MARKET_', 'SUMMARY_'))} - set(run['limited'])
    accepted, failed, dispatched, other = {}, {}, set(), {}
    for artifact in run['attempts'].get('investment_decision', ()):
        relative = artifact['relative_path']
        if not relative.endswith('/receipt.json'):
            continue
        receipt = _mapping(reader.json(relative))
        ticker = _safe_subject(relative.split('/')[1])
        if ticker not in subjects:
            continue
        obs = _mapping(receipt.get('execution_observation'))
        if obs.get('cli_started') is True:
            dispatched.add(ticker)
        folder = relative.rsplit('/', 1)[0]
        if receipt.get('classification') == 'ACCEPTED':
            raw = reader.artifact(folder+'/response.raw')
            report = _mapping(reader.json(folder+'/partition-validation.json'))
            if (not raw or raw['sha256'] != receipt.get('raw_sha256')
                    or report.get('requested_subjects') != [ticker]
                    or report.get('accepted_subjects') != [ticker] or report.get('rejected') != {}
                    or report.get('stage') != 'INVESTMENT_DECISION'
                    or report.get('request_sha256') != receipt.get('request_sha256')):
                other[ticker] = 'ACCEPTANCE_EVIDENCE_INCOMPLETE'
                continue
            value = reader.json(folder+'/response.raw')
            if ticker in accepted:
                raise _error('duplicate_integrated_raw_acceptance:'+ticker)
            accepted[ticker] = dict(semantic=value, provenance=dict(receipt_path=relative,
                raw_sha256=raw['sha256'], request_sha256=receipt['request_sha256'],
                stage_aggregate_complete=run['stages']['investment_decision'] is not None),
                kind='RECORDED_ACCEPTED_RAW')
        elif receipt.get('classification') == 'TRANSPORT_FAILURE':
            classification = _mapping(receipt.get('local_failure')).get('classification')
            if not classification and runtime_reader is not None and obs.get('invocation'):
                from app.services.quality_comparison_failure import usage_limit_event, USAGE_LIMIT
                invocation = _safe_subject(obs['invocation'])
                events_path = invocation+'/events.jsonl'
                event_pin = runtime_reader.artifact(events_path)
                if event_pin and obs.get('completed_turns') == 0 and obs.get('timeout_layer') is None:
                    event_bytes = runtime_reader._path(events_path).read_bytes()
                    if hashlib.sha256(event_bytes).hexdigest() == event_pin['sha256'] and usage_limit_event(event_bytes):
                        classification = USAGE_LIMIT
            failed[ticker] = classification or 'TRANSPORT_FAILURE'
        else:
            other[ticker] = receipt.get('classification', 'UNKNOWN')
    for ticker in accepted:
        failed.pop(ticker, None)
        other.pop(ticker, None)
    run['raw_decision_records'] = accepted
    retained = {stage: sum(a['relative_path'].endswith('/retained-revalidation.json') for a in run['attempts'].get(stage, ()))
                for stage in ('market','business_core')}
    return dict(planned_subjects=sorted(subjects), accepted_subjects=sorted(accepted),
        retained_prefix_receipts=retained,
        failed_subjects=failed, other_attempts=other, observed_dispatched_subjects=sorted(dispatched),
        no_recorded_dispatch_subjects=sorted(subjects-dispatched-set(accepted)-set(other)-set(failed)),
        aggregate_complete=run['stages']['investment_decision'] is not None,
        validate_complete=run['stages']['validate'] is not None,
        render_complete=run['stages']['render'] is not None,
        note='개별 raw 수락 영수증의 관측이며 전체 단계 수락·최종 문안·재개 권한이 아니다.')


def _observed_model(run: dict[str, Any], reader: _Reader | None) -> dict[str, Any]:
    """Observe requested model/effort from scoped CLI evidence, never a label.

    A profile string or caller's PRESERVED_PER_CALL_RECEIPTS marker is not an
    observed model. The optional runtime is read-only and explicitly supplied;
    neither the provider-resolved identity nor inference success is inferred.
    """
    observations, missing, conflicts = [], [], []
    for invocation, attempt in run["model_attempts"].items():
        if attempt["cli_started"] is False:
            continue
        if reader is None:
            missing.append(invocation)
            continue
        dispatch = _mapping(reader.json(invocation + "/market-cli-dispatch.json"))
        exited = _mapping(reader.json(invocation + "/market-cli-exit.json"))
        receipt = _mapping(reader.json(invocation + "/transport-receipt.json"))
        transport = _mapping(receipt.get("transport"))
        policy = _mapping(transport.get("execution_policy"))
        started = attempt["cli_started"] is True or exited.get("process_started") is True
        model, effort = dispatch.get("model"), dispatch.get("effort")
        if not started or not isinstance(model, str) or not model or not isinstance(effort, str) or not effort:
            missing.append(invocation)
            continue
        mismatches = [key for key, actual in (("model", model), ("effort", effort))
                      if policy.get(key) is not None and policy[key] != actual]
        for key in ("prompt_sha256", "schema_sha256"):
            if transport.get(key) and attempt.get(key) and transport[key] != attempt[key]:
                mismatches.append(key)
        if transport.get("request_id") and transport["request_id"] != invocation:
            mismatches.append("request_id")
        if mismatches:
            conflicts.append(dict(invocation=invocation, fields=sorted(mismatches)))
            continue
        observations.append(dict(invocation=invocation, model=model, effort=effort,
            execution_profile=policy.get("profile"), stage_receipt=attempt["stage_receipt"],
            dispatch_path=invocation + "/market-cli-dispatch.json"))
    identities = [dict(model=model, effort=effort) for model, effort in sorted(
        {(row["model"], row["effort"]) for row in observations})]
    incomplete = bool(missing or run["unscoped_attempts"])
    state = ("INCONSISTENT" if conflicts else "UNOBSERVED" if not observations else
             "PARTIAL" if incomplete else "OBSERVED")
    return dict(state=state, scope="CLI_REQUESTED_MODEL_AND_EFFORT", identities=identities,
        observed_invocations=observations, missing_invocations=sorted(missing),
        unscoped_stage_receipts=run["unscoped_attempts"], conflicts=conflicts,
        provider_resolved_model="UNOBSERVED", inference_success_proven=False,
        note="실제로 시작된 CLI 요청의 모델·effort 관측이다. 공급자 내부의 실효 모델명이나 분석 성공을 입증하지 않는다.")


def _subject_scope(run: dict[str, Any]) -> dict[str, Any]:
    ids = run["binding"].get("message_ids")
    complete = isinstance(ids, list) and all(isinstance(item, str) for item in ids)
    subjects = ids if complete else [key[1] for key in run["records"]]
    return dict(subjects=sorted({subject for subject in subjects
                                if not subject.startswith(("@", "MARKET_", "SUMMARY_"))}),
                source="child_binding.message_ids" if complete else "observed_stage_records",
                completeness="EXPECTED_ROSTER" if complete else "OBSERVED_ONLY")


def _changed_paths(old: Any, new: Any, prefix="") -> list[str]:
    if old == new:
        return []
    if isinstance(old, dict) and isinstance(new, dict):
        result = []
        for key in sorted(old.keys() | new.keys()):
            path = prefix + "/" + str(key).replace("~", "~0").replace("/", "~1")
            result.extend(_changed_paths(old.get(key), new.get(key), path) if key in old and key in new else [path])
        return result
    return [prefix or "/"]


def _observations(run: dict[str, Any]) -> dict[str, Any]:
    terminal = run["terminal"]
    acceptances = _mapping(terminal.get("model_acceptances"))
    counts = {k: v for k, v in acceptances.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
    return dict(
        terminal_present=bool(terminal), terminal_status=terminal.get("status"),
        completed_at=terminal.get("completed_at"),
        normal_messages_sent=terminal.get("normal_messages_sent"),
        failure_notifications_sent=terminal.get("failure_notifications_sent"),
        stage_statuses={s: _mapping(run["stages"][s]).get("status") for s in run["actual_stages"]},
        logical_views_are_separate_model_calls=run['logical_views_are_separate_model_calls'],
        model_counters_as_recorded=counts,
        integrated_partial_progress=run.get("integrated_progress"),
        ordinary_b2_outputs=sum(k[2] == "b2" and v["kind"] == "ORDINARY" for k, v in run["records"].items()),
        limited_subjects=run["limited"], message_count=len(run["messages"]),
        message_no_send_values=sorted({str(m.get("NO_SEND")) for m in run["messages"]}),
        render_scope_completion=terminal.get("completion_meaning"),
        newly_rendered_message_count=terminal.get("newly_rendered_message_count"),
        original_unchanged_message_count=terminal.get("original_unchanged_message_count"),
        note="수락·완료 상태는 저장된 관측값이다. 보고서 생성은 신규 모델 실행이나 분석 품질을 입증하지 않는다.",
    )


def _comparison_limits(baseline: dict[str, Any], candidate: dict[str, Any], metadata: dict[str, Any], rows: list[dict]) -> list[dict]:
    limits = []
    old, new = metadata.get("baseline_code"), metadata.get("candidate_code")
    old_commit = old.get("commit") if isinstance(old, dict) else old
    new_commit = new.get("commit") if isinstance(new, dict) else new
    limits.append(dict(axis="code", baseline=old, candidate=new,
        state="UNKNOWN" if old_commit is None or new_commit is None else
              "SAME" if old_commit == new_commit else "CHANGED"))
    models = [run["model_observation"] for run in (baseline, candidate)]
    observed = all(item["state"] == "OBSERVED" for item in models)
    limits.append(dict(axis="model", baseline=models[0]["identities"], candidate=models[1]["identities"],
        state=("SAME" if models[0]["identities"] == models[1]["identities"] else "CHANGED")
              if observed else "UNOBSERVED",
        baseline_observation_state=models[0]["state"], candidate_observation_state=models[1]["state"],
        scope="CLI_REQUESTED_MODEL_AND_EFFORT", provider_resolved_model="UNOBSERVED",
        note="보존된 물리 호출의 CLI 모델·effort만 비교한다. 메타데이터 표지/프로필 문자열의 차이를 실제 모델 변경으로 계산하지 않는다."))
    for field in _BINDING_FIELDS:
        old, new = baseline["binding"].get(field), candidate["binding"].get(field)
        if field == "limitation_subjects":
            old, new = baseline["limited"], candidate["limited"]
        state = "UNKNOWN" if old is None or new is None else "SAME" if old == new else "CHANGED"
        row = dict(axis=field, baseline=old, candidate=new, state=state)
        if field in {"consumed_source_sha256", "source_relationship_sha256", "cohort_sha256"}:
            if state == "CHANGED":
                row["state"] = "IDENTITY_CHANGED"
            row["note"] = "실행 결합 식별자의 비교다. 해시 차이만으로 금융 원본 내용·관측 시각·종목 집합이 바뀌었다고 해석하지 않는다."
        limits.append(row)
    scopes = [_subject_scope(run) for run in (baseline, candidate)]
    expected_scope = all(scope["completeness"] == "EXPECTED_ROSTER" for scope in scopes)
    limits.append(dict(axis="cohort_subjects", baseline=scopes[0], candidate=scopes[1],
        state=("SAME" if scopes[0]["subjects"] == scopes[1]["subjects"] else "CHANGED")
              if expected_scope else "OBSERVED_SCOPE_ONLY",
        note="예정 문안의 종목 집합과 실제 관측된 단계의 종목 집합을 구분한다. 일부 단계 부재만으로 등록군 변경을 단정하지 않는다."))
    limits.append(dict(axis="preserved_source_content", state="NOT_INDEPENDENTLY_VERIFIED",
        executor_reported_unchanged=metadata.get("original_bytes_unchanged"),
        original_source_sha256=metadata.get("original_source_sha256"),
        note="Source 전체 바이트 보존은 실행기의 검증 결과로 별도 기록한다. 이 비교기는 단계 산출물만 읽으므로 결합 해시나 전달 메타데이터로 금융 원본 내용의 변경/동일을 직접 인증하지 않는다."))
    if any(row["batch_provenance_changed"] for row in rows):
        limits.append(dict(axis="batch_partition", state="CHANGED",
            note="배치 구성은 모델 판단 문맥에 영향을 줄 수 있다. 대응은 배치 번호가 아닌 시장·종목·단계로 수행했다."))
    limits.append(dict(axis="causality", state="HUMAN_REVIEW_REQUIRED",
        note="코드·모델·배치·관측 시점 차이와 모델 변동성을 함께 검토한다. 한 번의 전후 비교로 코드만의 인과 효과나 투자 성과를 확정하지 않는다."))
    return limits


def _markdown(report: dict[str, Any]) -> str:
    lines = ["# Thesis Monitor 격리 품질 비교", "", "**상태: 비교 자료 생성 완료 / 판단 품질은 독립 검토 대기**", "",
        f"- 비교 모드: `{report['mode']}`", f"- 실행 종류(요청 메타데이터): `{report['execution_kind']}`",
        "- 이 보고서의 금융·모델 호출: 0회 / 운영 적용·발송: 없음",
        "- 변경 건수와 수락 건수는 분석 품질 점수가 아니다. 이전 문안과 새 문안의 근거·한계·행동 대안을 직접 비교한다.", "",
        "## 저장 결과 관측", "", "| 관측 | 기준본 | 후보본 |", "|---|---|---|"]
    for label, key in (("terminal", "terminal_status"), ("문안 수", "message_count"),
                       ("일반 B2 출력 수", "ordinary_b2_outputs"), ("제한 종목", "limited_subjects"),
                       ("기록된 완료 시각", "completed_at")):
        values = [report["observations"][side].get(key) for side in ("baseline", "candidate")]
        lines.append("| " + label + " | " + " | ".join(str(v).replace("|", "\\|") for v in values) + " |")
    for side, label in (("baseline", "기준본"), ("candidate", "후보본")):
        progress = report['observations'][side].get('integrated_partial_progress')
        if progress is not None:
            lines.extend(["", f"- {label} 개별 투자판단 수락: {len(progress['accepted_subjects'])}/{len(progress['planned_subjects'])} (전체 단계 완료: {progress['aggregate_complete']})",
                f"  - 실패: {progress['failed_subjects']} / 전송 기록 없음: {progress['no_recorded_dispatch_subjects']}",
                f"  - VALIDATE: {progress['validate_complete']} / RENDER: {progress['render_complete']}"])
    if report["mode"] == "RENDER":
        observed = report["observations"]["candidate"]
        lines.extend(["", "렌더 COMPLETE는 요청 범위의 처리 완료만 뜻한다. 비선택·제한 경로만 포함하면 새 렌더가 0개일 수 있다.",
            f"후보 기록 기준 새 렌더 {observed['newly_rendered_message_count']}개 / 원문 그대로 {observed['original_unchanged_message_count']}개. 미기록(None)은 수량을 확인하지 못했다는 뜻이다."])
    lines.extend(["", "LIVE_MODEL 표시는 실행 의도를 나타낸다. 실제 호출·정리·완료 확인은 새 원장과 worker 영수증을 따로 대조해야 하며, 합성 시험 결과를 실제 모델 실행 성공으로 계산하지 않는다.",
        "", "## 시장·종목·단계 비교", "", "| 시장 | 종목 | 단계 | 내용 비교 | 배치 변경 | 전체 차이 |",
        "|---|---|---|---|---|---|"])
    if any(not report['observations'][side]['logical_views_are_separate_model_calls']
           for side in ('baseline', 'candidate')):
        lines[lines.index('## 시장·종목·단계 비교'):lines.index('## 시장·종목·단계 비교')] = [
            '통합 경로의 CORE/A 및 B/B2 표시는 같은 응답에서 검증한 비교용 의미 뷰다. 실제 호출 단계는 BUSINESS_CORE와 INVESTMENT_DECISION이며, 파생 뷰를 별도 호출·수락 건수로 세지 않는다.', '',
        ]
    if report["mode"] == "STAGE":
        lines[lines.index("## 시장·종목·단계 비교"):lines.index("## 시장·종목·단계 비교")] = [
            "STAGE는 동결 Source에서 선택 종료 단계까지 공통 엔진으로 새 실행한 범위를 비교한다. 과거 수락본을 새 전송 권한으로 이식하거나 단일 B2를 독립 재실행한 결과가 아니다. 선택 단계 종결은 전체 분석·렌더 완료와 다르다.", "",
        ]
    for row in report["comparisons"]:
        link = "[UTF-8 diff](" + row["diff"] + ")" if row.get("diff") else "동일 또는 양쪽 제한 경로"
        lines.append(f"| {row['market']} | {row['ticker']} | {row['stage']} | {row['state']} | {'있음' if row['batch_provenance_changed'] else '없음'} | {link} |")
    lines.extend(["", "문안의 실제 텍스트는 `messages/`의 before/after 파일로도 보존했다. 원본 파일은 다시 쓰지 않았다.",
        "", "## 비교 해석의 한계", ""])
    for side, label in (("baseline", "기준본"), ("candidate", "후보본")):
        observation = report["model_observations"][side]
        identities = ", ".join(item["model"] + " / " + item["effort"]
                               for item in observation["identities"]) or "미관측"
        lines.append(f"- {label} CLI 요청 모델: {identities} · {observation['state']} · 직접 연결된 호출 {len(observation['observed_invocations'])}건")
    lines.append("- 공급자 내부의 실효 모델명은 별도 미관측이다. 모델 카탈로그·프로필 이름·호출 의도만으로 실행 성공을 인정하지 않는다.")
    for limit in report["comparison_limits"]:
        if limit["state"] != "SAME":
            lines.append(f"- `{limit['axis']}`: {limit['state']}" + (" — " + limit["note"] if limit.get("note") else ""))
    lines.extend(["", "금융 자료의 동결 근거와 실제 호출 원장 정보는 `comparison.json`의 supplied_metadata에 있다. 메타데이터에 적힌 주장만으로 원본 해시 검증이나 전송 권한을 새로 부여하지 않는다.",
        "", "## 직접 확인할 판단 품질", ""])
    lines.extend("- " + topic for topic in _REVIEW_TOPICS)
    lines.extend(["", "미완료·제한·미제안은 서로 다르다. WRD와 같은 명시적 제한 경로는 정상 B/B2 출력 부재를 실패나 통과로 바꾸지 않는다.", ""])
    return "\n".join(lines)


def write_comparison_report(*, baseline_root: Path, candidate_root: Path,
                            output_root: Path, metadata: dict,
                            baseline_model_runtime_root: Path | None = None,
                            candidate_model_runtime_root: Path | None = None) -> dict:
    """Write a new comparison directory without modifying either input root.

    ``metadata.mode`` is FULL, STAGE or RENDER. ``execution_kind`` defaults to
    READ_ONLY_COMPARISON; LIVE_MODEL is a caller declaration, never proof of
    completion. Optional selected_stages/selected_subjects limit the comparison,
    while artifact observations still describe both entire supplied stage roots.
    Return the same object written to comparison.json.

    Optional model runtime roots are explicit read-only evidence inputs. Only
    invocation IDs already recorded in each run's stage receipts are read.
    Missing runtime evidence remains UNOBSERVED; metadata is not a substitute.
    """
    if not isinstance(metadata, dict):
        raise _error("metadata_not_mapping")
    # Copy and reject non-JSON/NaN values before creating any directory.
    metadata = json.loads(_json(metadata))
    mode = str(metadata.get("mode", "FULL")).upper()
    if mode not in {"FULL", "STAGE", "RENDER"}:
        raise _error("invalid_mode")
    kind = str(metadata.get("execution_kind", "READ_ONLY_COMPARISON")).upper()
    if kind not in EXECUTION_KINDS:
        raise _error("invalid_execution_kind")
    selected_stages = metadata.get("selected_stages")
    if selected_stages is not None and (
        not isinstance(selected_stages, list) or not all(isinstance(s, str) and s.lower() in STAGES for s in selected_stages)
    ):
        raise _error("invalid_selected_stages")
    selected_subjects = metadata.get("selected_subjects")
    if selected_subjects is not None and (
        not isinstance(selected_subjects, list) or not all(isinstance(s, str) for s in selected_subjects)
    ):
        raise _error("invalid_selected_subjects")
    # A pure render trial has no newly executed production VALIDATE stage. Its
    # absence must not look like a missing/failed stage in the comparison.
    active_stages = {"render"} if mode == "RENDER" else set(STAGES)
    if selected_stages is not None:
        selected = {s.lower() for s in selected_stages}
        if 'business_core' in selected:
            selected |= {'core', 'a'}
        if 'investment_decision' in selected:
            selected |= {'b', 'b2'}
        active_stages &= selected | {"validate", "render"}
    readers = {"baseline": _Reader(baseline_root), "candidate": _Reader(candidate_root)}
    runtime_paths = {side: _safe_path(path) for side, path in (
        ("baseline", baseline_model_runtime_root), ("candidate", candidate_model_runtime_root))
        if path is not None}
    runtime_readers = {side: _Reader(path) for side, path in runtime_paths.items() if path.is_dir()}
    all_readers = [*readers.values(), *runtime_readers.values()]
    output = _private_output_path(output_root)
    if output.exists():
        raise _error("output_exists")
    protected = {reader.root for reader in readers.values()}
    protected.update(runtime_paths.values())
    protected.update(parent for reader in readers.values() for parent in _preserved_run_roots(reader.root))
    if any(output.is_relative_to(root) or root.is_relative_to(output) for root in protected):
        raise _error("output_overlaps_input")
    runs = {name: _read_run(reader) for name, reader in readers.items()}
    for side, run in runs.items():
        run["model_observation"] = _observed_model(run, runtime_readers.get(side))
        run["integrated_progress"] = _integrated_progress(run, readers[side], runtime_readers.get(side))
    baseline, candidate = runs["baseline"], runs["candidate"]
    # Add raw-to-raw comparison only when an integrated stage is incomplete.
    # Never label a partial wire response as a completed derived B/B2 result.
    if any(run.get('integrated_progress') and not run['integrated_progress']['aggregate_complete']
           for run in runs.values()):
        for run in runs.values():
            for ticker, record in run.get('raw_decision_records', {}).items():
                run['records'][(run['market'], ticker, 'investment_decision')] = record
    rows, files = [], {}
    keys = baseline["records"].keys() | candidate["records"].keys()
    for key in sorted(keys, key=lambda k: (STAGES.index(k[2]), k[0], k[1])):
        market, ticker, stage = key
        if stage not in active_stages:
            continue
        if selected_subjects is not None and ticker not in selected_subjects and not ticker.startswith(("@", "MARKET_", "SUMMARY_")):
            continue
        old, new = baseline["records"].get(key), candidate["records"].get(key)
        limited_missing = {"LIMITED_NO_ORDINARY_MODEL_OUTPUT"}
        if old and new and old["kind"] in limited_missing and new["kind"] in limited_missing:
            state = "LIMITED_NO_ORDINARY_MODEL_OUTPUT"
        elif old is None:
            state = "CANDIDATE_ONLY"
        elif new is None:
            state = "BASELINE_ONLY"
        else:
            state = "UNCHANGED" if old["semantic"] == new["semantic"] and old["kind"] == new["kind"] else "CHANGED"
        old_value, new_value = (old or {}).get("semantic"), (new or {}).get("semantic")
        old_prov, new_prov = (old or {}).get("provenance", {}), (new or {}).get("provenance", {})
        row = dict(market=market, ticker=ticker, stage=stage, state=state,
            baseline_kind=(old or {}).get("kind"), candidate_kind=(new or {}).get("kind"),
            baseline_semantic_sha256=_digest(old_value) if old else None,
            candidate_semantic_sha256=_digest(new_value) if new else None,
            baseline_provenance=old_prov, candidate_provenance=new_prov,
            batch_provenance_changed=old_prov.get("batch") != new_prov.get("batch"),
            changed_paths=_changed_paths(old_value, new_value), diff=None)
        name = stage + "-" + hashlib.sha256((market + "\x00" + ticker).encode()).hexdigest()[:20]
        if state in {"CHANGED", "BASELINE_ONLY", "CANDIDATE_ONLY"}:
            relative = "diffs/" + name + ".diff"
            old_text, new_text = _json(old_value) if old else "", _json(new_value) if new else ""
            # Prefix output kind so an ordinary/limited transition is visible even
            # if the semantic payload happens to be identical.
            if old and new and old["kind"] != new["kind"]:
                old_text = _json(dict(kind=old["kind"], output=old_value))
                new_text = _json(dict(kind=new["kind"], output=new_value))
            files[relative] = "".join(difflib.unified_diff(old_text.splitlines(True), new_text.splitlines(True),
                fromfile="baseline/" + "/".join(key), tofile="candidate/" + "/".join(key)))
            row["diff"] = relative
        if stage == "render":
            row["message_files"] = {}
            for side, value, record in (("before", old_value, old), ("after", new_value, new)):
                if record and isinstance(value, dict):
                    relative = "messages/" + name + "." + side + ".txt"
                    files[relative] = str(value.get("text", ""))
                    row["message_files"][side] = relative
        rows.append(row)
    for reader in all_readers:
        reader.unchanged()
    report = dict(contract="isolated-quality-comparison-report-v1", status="COMPARISON_WRITTEN",
        quality_status="HUMAN_REVIEW_PENDING", mode=mode, execution_kind=kind,
        operational_result=False, model_calls_during_report=0, financial_calls_during_report=0,
        actual_live_execution_verified_by_report=False,
        roots={name: str(reader.root) for name, reader in readers.items()}, output_root=str(output),
        supplied_metadata=metadata, observations={name: _observations(run) for name, run in runs.items()},
        model_observations={side: run["model_observation"] for side, run in runs.items()},
        model_runtime_roots={side: str(path) for side, path in runtime_paths.items()},
        model_runtime_artifacts={side: sorted(reader.inventory.values(), key=lambda r: r["relative_path"])
                                 for side, reader in runtime_readers.items()},
        bindings={name: {k: run["binding"][k] for k in _BINDING_FIELDS if k in run["binding"]} for name, run in runs.items()},
        comparison_counts=dict(Counter(row["state"] for row in rows)), comparisons=rows,
        comparison_limits=_comparison_limits(baseline, candidate, metadata, rows),
        review_topics=_REVIEW_TOPICS,
        artifacts={name: sorted(reader.inventory.values(), key=lambda r: r["relative_path"]) for name, reader in readers.items()},
        original_files_read_unchanged=True,
        note="내용 변경·형식 수락·투자 판단 품질을 구분한다. 검토한 파일의 해시는 읽은 바이트만 입증하며 전체 Source 봉인을 재검증한 것은 아니다.")
    files["comparison.json"] = _json(report)
    files["comparison.md"] = _markdown(report)
    # Nothing is written until the entire comparison is assembled. Exclusive
    # directory/file creation prevents accidental replacement of a previous trial.
    _write_private_files(output, files)
    for reader in all_readers:
        reader.unchanged()
    return report
