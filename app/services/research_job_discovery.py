"""Read existing private research jobs by security; serialize only intake writes.

The worker remains the only dispatch owner.  Observation never repairs a state,
expires a request, clears a dispatch receipt, or grants execution authority.
"""
from contextlib import contextmanager
import fcntl
import json
import os
import re
import stat

from app.services.dated_research_model import digest, encoded
from app.services.market_session import KR_EXCHANGES, US_EXCHANGES
from app.services.on_demand_research import _cutoff, _venue
from app.services.research_artifact_budget import plain_path
from app.services.research_jobs import REQUEST_ID, SUBJECT, _check_stored_context, _selection, private_file


ACTIVE_DISPATCH = "ACTIVE_RESEARCH_DISPATCH.json"
PENDING = {"APPROVAL_REQUIRED", "QUEUED", "RUNNING"}
TERMINAL = {"READY", "FAILED", "MISSING_SOURCE", "UNSUPPORTED", "PLANNED"}
UNRESOLVED = {"EXECUTION_OUTCOME_UNVERIFIED", "GENERATION_ALREADY_CLAIMED", "EXECUTION_RECONCILIATION_REQUIRED"}
READ_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError)
REFERENCE = r"MODEL_[A-Z][A-Z0-9_]{0,30}"


def _reasons(values, *, limit=8):
    """Bound only the public projection; originals and completeness stay intact."""
    safe = [value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_:-]{1,100}", value)
            else "RESEARCH_REASON_NOT_REPRESENTABLE" for value in values]
    if len(safe) > limit:
        return [*safe[:limit - 1], "ADDITIONAL_RESEARCH_REASONS_" + str(len(safe) - limit + 1)]
    return safe


def _subject(value):
    """Return a normalized hint only when all three security fields are present."""
    try:
        normalized = _selection({**value, "request_id": "lookup"})
        market = normalized["market"]
        symbol = r"[0-9]{6}" if market == "KR" else r"[A-Z][A-Z0-9.-]{0,11}"
        venues = KR_EXCHANGES if market == "KR" else US_EXCHANGES
        if (not re.fullmatch(symbol, normalized["ticker"])
                or normalized["exchange"] not in {_venue(item) for item in venues}):
            return None
        return {key: normalized[key] for key in SUBJECT[:3]}
    except (KeyError, ValueError, TypeError, AttributeError):
        return None


def _security_key(subject):
    # KRX is the existing generic alias for a Korean 6-digit security. Keep
    # precise stored venues for status follow-ups, but do not admit duplicates
    # by alternating KRX/KOSPI/KOSDAQ. US listing venues remain distinct.
    if (subject["market"] == "KR" and re.fullmatch(r"[0-9]{6}", subject["ticker"])
            and subject["exchange"] in {"KRX", "KOSPI", "KOSDAQ"}):
        return dict(subject, exchange="KRX")
    return subject


def _read(path):
    try:
        value = json.loads(private_file(path))
        if not isinstance(value, dict):
            raise ValueError("research_object_required")
        return value, False
    except FileNotFoundError:
        return None, False
    except READ_ERRORS:
        return None, True


@contextmanager
def admission_lock(jobs, selection):
    """Same-security check/create boundary, independent of long-running leases."""
    key = digest(encoded(_security_key({name: selection[name] for name in SUBJECT[:3]})))
    path = jobs.root / ("admission-" + key + ".lock")
    fd = os.open(path, os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise ValueError("private_research_admission_lock_required")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def list_for_subject(jobs, args):
    selection = _selection({**args, "request_id": "lookup"})
    subject = {key: selection[key] for key in SUBJECT[:3]}
    if _subject(subject) is None:
        raise ValueError("invalid_research_subject")
    security = _security_key(subject)
    limit = args.get("limit", 25)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("invalid_research_job_limit")
    rows, missing = [], []
    active, active_error = _read(jobs.root / ACTIVE_DISPATCH)
    active_id = active.get("request_id") if active else None
    if active_error or active is not None and (
            not isinstance(active_id, str) or not re.fullmatch(REQUEST_ID, active_id)):
        missing.append("ACTIVE_RESEARCH_DISPATCH_UNREADABLE")
        active_id = None
    try:
        ids = {path.stem for directory in (jobs.requests, jobs.states) for path in directory.iterdir()
               if path.suffix == ".json" and re.fullmatch(REQUEST_ID, path.stem)}
    except OSError:
        ids = set()
        missing.append("RESEARCH_JOB_DIRECTORY_UNREADABLE")
    if active_id:
        ids.add(active_id)
    for request_id in sorted(ids):
        record, record_error = _read(jobs.requests / (request_id + ".json"))
        state, state_error = _read(jobs.states / (request_id + ".json"))
        raw_selection = record.get("selection") if record else None
        hints = [hint for value in (raw_selection, state) if (hint := _subject(value)) is not None]
        if hints and security not in [_security_key(hint) for hint in hints]:
            # A damaged, but identifiable, other security does not block this one.
            continue
        if not hints:
            missing.append("UNSCOPED_RESEARCH_JOB:" + request_id)
            continue
        if record and "monitoring_registration" in record and not record_error and not state_error:
            if request_id == active_id:
                missing.append("ACTIVE_DISPATCH_SCOPE_UNVERIFIED")
            continue
        actual = _subject(raw_selection) or next(hint for hint in hints if _security_key(hint) == security)
        row = dict(**actual, request_id=request_id, status="UNAVAILABLE", blocking=True, missing=[])
        try:
            if (record_error or state_error or record is None or raw_selection is None
                    or _security_key(_subject(raw_selection)) != security
                    or raw_selection.get("request_id") != request_id):
                raise ValueError("research_job_scope_unverified")
            _check_stored_context(record)
            observed = jobs.read_state(record)
            if not isinstance(observed, dict) or observed.get("status") not in PENDING | TERMINAL:
                raise ValueError("research_job_state_unverified")
            reasons = observed.get("missing", [])
            if not isinstance(reasons, list) or not all(isinstance(item, str) for item in reasons):
                raise ValueError("research_job_missing_unverified")
            unresolved = bool(UNRESOLVED.intersection(reasons))
            blocking = observed["status"] in PENDING
            effective = None
            if observed["status"] in PENDING and record.get("execution"):
                effective = jobs.status(raw_selection)
                inherited = [reason for reason in effective.get("missing", []) if reason in UNRESOLVED]
                if inherited:
                    unresolved = True
                    reasons = list(dict.fromkeys([*reasons, *inherited]))
            elif observed["status"] == "RUNNING":
                unresolved = True
                reasons = [*reasons, "EXECUTION_SCOPE_UNVERIFIED"]
            if request_id == active_id:
                execution = record.get("execution") or {}
                expected = dict(request_id=request_id, run_id=execution.get("run_id"),
                                admitted_plan_sha256=observed.get("admitted_plan_sha256"))
                if active != expected or observed["status"] != "RUNNING":
                    unresolved = True
                    reasons = [*reasons, "ACTIVE_DISPATCH_OUTCOME_UNVERIFIED"]
            elif observed["status"] in {"APPROVAL_REQUIRED", "QUEUED"} and record.get("execution"):
                # Use the existing execution gate, not a new intake timeout. A
                # deferred latest request has no fixed window and stays queued.
                if effective.get("status") == "FAILED" and effective.get("missing") == ["EXECUTION_WINDOW_EXPIRED"]:
                    run_id = record["execution"].get("run_id")
                    if not isinstance(run_id, str) or not re.fullmatch(REFERENCE, run_id):
                        raise ValueError("research_generation_scope_unverified")
                    if plain_path(jobs.runs / run_id).exists():
                        unresolved = True
                        reasons = [*reasons, "GENERATION_OUTCOME_UNVERIFIED"]
                    else:
                        blocking = False
                        reasons = [*reasons, "EXECUTION_WINDOW_EXPIRED_UNDISPATCHED"]
            row.update(status=observed["status"], blocking=blocking or unresolved,
                       missing=_reasons(reasons), unresolved=unresolved)
            if reference := observed.get("research_reference"):
                if not isinstance(reference, str) or not re.fullmatch(REFERENCE, reference):
                    raise ValueError("research_reference_unverified")
                row["research_reference"] = reference
            if cutoff := record.get("analysis_as_of") or raw_selection.get("analysis_as_of"):
                if not isinstance(cutoff, str) or len(cutoff) > 64:
                    raise ValueError("research_cutoff_unverified")
                row["analysis_as_of"] = _cutoff(cutoff).isoformat()
        except READ_ERRORS:
            row.update(status="UNAVAILABLE", blocking=True, unresolved=True,
                       missing=["RESEARCH_JOB_STATE_UNVERIFIED"])
        rows.append(row)
    active_count = sum(row["blocking"] and not row["unresolved"] for row in rows)
    unresolved_count = sum(row["unresolved"] for row in rows) + len(missing)
    status = ("RESEARCH_STATUS_UNAVAILABLE" if unresolved_count else
              "ACTIVE_RESEARCH_FOUND" if active_count else "NO_ACTIVE_RESEARCH")
    rows.sort(key=lambda row: (not row["blocking"], not row["unresolved"], row["request_id"]))
    return dict(**subject, status=status, observation_complete=not unresolved_count,
                active_count=active_count, unresolved_count=unresolved_count, total_count=len(rows),
                jobs=rows[:limit], truncated=len(rows) > limit, missing=_reasons(missing, limit=32),
                NO_SEND=True, model_executed=False)


def admission_blocker(jobs, selection):
    observed = list_for_subject(jobs, selection)
    if observed["status"] == "NO_ACTIVE_RESEARCH":
        return None
    common = dict(**{key: selection[key] for key in SUBJECT}, NO_SEND=True,
                  model_executed=False, new_request_created=False)
    blocking = next((item for item in observed["jobs"] if item["blocking"]), None)
    if blocking:
        common.update(existing_request_id=blocking["request_id"], existing_status=blocking["status"],
                      existing_exchange=blocking["exchange"])
        if reference := blocking.get("research_reference"):
            common["research_reference"] = reference
    if observed["status"] == "RESEARCH_STATUS_UNAVAILABLE":
        reasons = [*observed["missing"]]
        for item in observed["jobs"]:
            if item["unresolved"]:
                reasons.extend(item["missing"])
        return dict(common, status="RESEARCH_STATUS_UNAVAILABLE", missing=_reasons(sorted(set(reasons)), limit=32))
    return dict(common, status="ACTIVE_RESEARCH_EXISTS", missing=["FOLLOW_EXISTING_RESEARCH_REQUEST"])
