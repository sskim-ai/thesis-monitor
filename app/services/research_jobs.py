"""Private research request handoff and runtime reads of the existing Catalog format."""
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import stat

from app.services.dated_research_model import digest, encoded, stock_chart_reference
from app.services.common_research_policy import (
    COMMON_ENGINE, QUEUE_APPROVAL, STANDING_IDENTITY_SECONDS, STANDING_RESEARCH, common_profile, standing_deadline,
    execution_fields,
)
from app.services.on_demand_research import _cutoff, _venue, prepare_research_request
from app.services.research_artifact_budget import plain_path
from app.services.research_personal_context import bind_personal_context, parse_personal_context, private_context_envelope
from app.services.stock_chart_handoff import load_handoff_receipt
from app.services.stock_chart_saved_research import load_saved_research, read_pinned, saved_ticker_research
from app.services.unified_run_artifacts import durable_json


REQUEST_ID = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"
SUBJECT = ("ticker", "market", "exchange", "request_id")
REUSED_SELECTION = ("analysis_as_of", "stock_receipt_reference", "reuse_existing", "request_fresh")
PRIVATE_JSON_LIMIT = 2 * 1024**2


def private_file(path, *, max_bytes=PRIVATE_JSON_LIMIT):
    # Larger reads are explicit at Stock transport call sites only.
    from app.services.research_stock_transport_limits import COMMON_TRANSPORT_BYTES
    if type(max_bytes) is not int or not 0 < max_bytes <= COMMON_TRANSPORT_BYTES:
        raise ValueError("invalid_private_research_file_limit")
    path = plain_path(path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or not 0 < info.st_size <= max_bytes):
            raise ValueError("invalid_private_research_file")
        raw = source.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError("private_research_file_capacity")
        return raw


def _private_directory(path):
    path = plain_path(path)
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("private_research_job_directory_required")
    return path


def _selection(args):
    selection = {key: args[key] for key in SUBJECT}
    if not re.fullmatch(REQUEST_ID, selection["request_id"]):
        raise ValueError("invalid_research_request_id")
    selection.update(ticker=selection["ticker"].upper(), exchange=_venue(selection["exchange"]))
    if selection["market"] not in {"KR", "US"}:
        raise ValueError("invalid_research_market")
    return selection


def _response(selection, state, **fields):
    return {**{key: selection[key] for key in SUBJECT}, "status": state, "NO_SEND": True, **fields}


def _scope_is_equal(first, second):
    return all(first[key] == second[key] for key in SUBJECT)


def _same_research_request(record, selection):
    saved = record["selection"]
    if saved == selection:
        return True
    requested = selection["analysis_as_of"]
    if dict(saved, analysis_as_of=requested) != selection:
        return False
    if requested is None:
        return True
    effective = (saved.get("analysis_as_of") or record.get("analysis_as_of")
                 or (record.get("execution") or {}).get("analysis_as_of")
                 or (record["public"].get("approval_plan") or {}).get("analysis_as_of"))
    if not effective:
        return False
    try:
        return _cutoff(requested) == _cutoff(effective)
    except (TypeError, ValueError):
        return False


def _check_stored_context(record):
    personal = record.get("personal_context")
    pinned = record["selection"].get("personal_context_sha256")
    execution = record.get("execution")
    if personal is None and pinned is None:
        if execution and "research_personal_context" in execution:
            raise ValueError("research_context_binding_changed")
        return
    if not isinstance(personal, dict) or personal.get("sha256") != pinned:
        raise ValueError("research_context_binding_changed")
    if parse_personal_context(personal.get("raw_json")) != personal:
        raise ValueError("research_context_binding_changed")
    context = personal["payload"]
    if ((context["analysis_as_of"] is not None and record.get("analysis_as_of") != context["analysis_as_of"])
        or record["selection"].get("stock_receipt_reference") != (context["stock"] or {}).get("receipt_reference") or
        execution and execution.get("research_personal_context") != private_context_envelope(personal)):
        raise ValueError("research_context_binding_changed")


def _public_status(record, result, published_context=None):
    public = {k: v for k, v in result.items() if k not in {"admitted_plan_sha256", "queue_approval", "operator_closure"}}
    if cutoff := record.get("analysis_as_of"):
        public["analysis_as_of"] = cutoff
    public["phase"] = result["status"]
    if result["status"] == "READY":
        public["model_executed"] = record.get("execution") is not None
    elif result["status"] in {"APPROVAL_REQUIRED", "PLANNED", "QUEUED", "MISSING_SOURCE", "UNSUPPORTED"}:
        public["model_executed"] = False
    if personal := record.get("personal_context"):
        public["research_context"] = {
            "sha256": personal["sha256"], "version": personal["payload"]["version"],
            "stock_receipt_reference": record["selection"]["stock_receipt_reference"],
            "state": "CONSUMED" if published_context else record["personal_context_state"],
        }
    return public


@lru_cache(maxsize=2)
def _issuer_index(path, sha256):
    from app.providers.opendart_corp_codes import _parse_corp_code_zip
    from app.services.on_demand_research_sources import _pinned_body

    rows = _parse_corp_code_zip(_pinned_body(dict(path=path, sha256=sha256)))
    index = {}
    for row in rows:
        if row.stock_code:
            index.setdefault(row.stock_code, []).append(row.corp_code)
    return index


class ResearchJobs:
    def __init__(self, root, *, base_catalog, policy, receipt_dir=None, archive=None):
        self.root = _private_directory(Path(root))
        self.requests = _private_directory(self.root / "requests")
        self.states = _private_directory(self.root / "states")
        self.runs = _private_directory(self.root / "runs")
        self.publications = _private_directory(self.root / "publications")
        self.index = self.root / "CATALOG.json"
        self.base_pin = base_catalog
        self.base = read_pinned(base_catalog)
        self.policy = policy
        self.receipt_dir = receipt_dir
        self.archive = archive

    def catalog_snapshot(self, *, strict=False):
        """Read one immutable pointer snapshot; the startup Catalog remains the fallback."""
        try:
            raw = private_file(self.index)
        except FileNotFoundError:
            return self.base, self.base_pin
        except (ValueError, OSError):
            if strict:
                raise
            return self.base, self.base_pin
        try:
            catalog = json.loads(raw)
            if {k: v for k, v in catalog.items() if k != "research"} != {
                    k: v for k, v in self.base.items() if k != "research"}:
                raise ValueError("base_catalog_metadata_changed")
            research = catalog["research"]
            for ticker, entries in self.base["research"].items():
                for ref, entry in entries.items():
                    if research.get(ticker, {}).get(ref) != entry:
                        raise ValueError("base_catalog_entry_changed")
            for ticker, entries in research.items():
                for ref, entry in entries.items():
                    if ref in self.base["research"].get(ticker, {}):
                        continue
                    if set(entry) != {"input", "accepted", "stock"} or any(
                            not plain_path(Path(pin["path"])).is_relative_to(self.publications)
                            for pin in entry.values() if pin is not None):
                        raise ValueError("unexpected_publication_path")
            return catalog, dict(path=str(self.index), sha256=digest(raw))
        except (ValueError, KeyError, TypeError, AttributeError):
            if strict:
                raise
            return self.base, self.base_pin

    def request_record(self, request_id):
        if not re.fullmatch(REQUEST_ID, request_id):
            raise ValueError("invalid_research_request_id")
        record = json.loads(private_file(self.requests / (request_id + ".json")))
        _check_stored_context(record)
        return record

    def read_state(self, record):
        selection = record["selection"]
        try:
            state = json.loads(private_file(self.states / (selection["request_id"] + ".json")))
        except FileNotFoundError:
            return record.get("initial_queue_state", record["public"])
        if not _scope_is_equal(selection, state) or state.get("research_reference") != record["public"].get("research_reference"):
            raise ValueError("research_state_scope_changed")
        return state

    def state(self, record, status, **details):
        result = _response(record["selection"], status, research_reference=record["public"]["research_reference"], **details)
        durable_json(self.states / (record["selection"]["request_id"] + ".json"), result)
        return result

    def status(self, args):
        subject = _selection(args)
        try:
            record = self.request_record(subject["request_id"])
        except FileNotFoundError:
            return _response(subject, "NOT_FOUND")
        if not _scope_is_equal(subject, record["selection"]):
            return _response(subject, "REQUEST_CONFLICT")
        if "monitoring_registration" in record:
            return _response(subject, "NOT_FOUND")
        result = self.read_state(record)
        published_context = None
        if result["status"] == "READY":
            reference = result["research_reference"]
            catalog, _ = self.catalog_snapshot()
            saved_result = saved_ticker_research(catalog, ticker=subject["ticker"], research_reference=reference)
            if saved_result["status"] != "RESEARCH_RESULT_READY":
                return _public_status(record, _response(subject, "UNAVAILABLE", research_reference=reference,
                                                        missing=["SEALED_RESEARCH_RESULT"]))
            if personal := record.get("personal_context"):
                published_context = saved_result.get("research_context") or {}
                if (published_context.get("sha256") != personal["sha256"]
                        or published_context.get("state") != "CONSUMED"):
                    return _public_status(record, _response(subject, "UNAVAILABLE", research_reference=reference,
                                                            missing=["SEALED_RESEARCH_CONTEXT"]))
        if record["execution"] and result["status"] in {"APPROVAL_REQUIRED", "QUEUED", "RUNNING"}:
            execution = record["execution"]
            end = (execution["execution_window"]["ends_at"]
                   if result["status"] == "RUNNING" or execution.get("citation_recovery")
                   or (result["status"] == "QUEUED" and execution.get("engine_version") == COMMON_ENGINE)
                   else execution["analysis_as_of"])
            if datetime.now(timezone.utc) >= _cutoff(end):
                if result["status"] == "RUNNING" and execution.get("engine_version") == COMMON_ENGINE:
                    return _public_status(record, _response(subject, "RUNNING",
                        research_reference=result["research_reference"], missing=["EXECUTION_OUTCOME_UNVERIFIED"]))
                return _public_status(record, _response(subject, "FAILED", research_reference=result["research_reference"],
                                                        missing=["EXECUTION_WINDOW_EXPIRED"]))
        return _public_status(record, result, published_context)

    def list_for_subject(self, args):
        from app.services.research_job_discovery import list_for_subject

        return list_for_subject(self, args)

    def request(self, args, *, authenticated_ingress=False):
        from app.services.research_job_discovery import admission_blocker, admission_lock

        selection = _selection(args)
        # Exact Request ID follow-ups retain the existing immutable selection
        # comparison. A different ID cannot bypass an ongoing request.
        try:
            self.request_record(selection["request_id"])
        except FileNotFoundError:
            pass
        else:
            return self._request(args, authenticated_ingress=authenticated_ingress)
        config = self.policy.get("common_research")
        profile = common_profile(config, selection["market"].lower()) if config is not None else None
        query_only = (profile is not None and profile.get("authority") == STANDING_RESEARCH
                      and args.get("intent", "PLAN") == "PLAN")
        if query_only:
            return (admission_blocker(self, selection)
                    or self._request(args, authenticated_ingress=authenticated_ingress))
        # This lock is held only for local check/plan/create, never for Source,
        # model work, the shared provider lease, or a worker execution.
        with admission_lock(self, selection):
            try:
                self.request_record(selection["request_id"])
            except FileNotFoundError:
                if blocked := admission_blocker(self, selection):
                    return blocked
            return self._request(args, authenticated_ingress=authenticated_ingress)

    def _request(self, args, *, authenticated_ingress=False):
        selection = _selection(args)
        execute_research = authenticated_ingress and args.get("intent") == "EXECUTE_RESEARCH"
        fixed = {**selection, **{k: args.get(k) for k in REUSED_SELECTION}}
        fixed.update(reuse_existing=args.get("reuse_existing", True), request_fresh=args.get("request_fresh", False))
        personal = None
        if "context_json" in args:
            personal = parse_personal_context(args["context_json"])
            fixed.update(analysis_as_of=fixed["analysis_as_of"] or personal["payload"]["analysis_as_of"],
                         personal_context_sha256=personal["sha256"])
        # Intent selects the remote interaction. It never changes or authorizes the frozen research request.
        try:
            previous = self.request_record(selection["request_id"])
        except FileNotFoundError:
            previous = None
        if previous is None:
            config = self.policy.get("common_research")
            profile = common_profile(config, selection["market"].lower()) if config is not None else None
            query_only = (profile is not None and profile.get("authority") == STANDING_RESEARCH
                          and args.get("intent", "PLAN") == "PLAN")
            if personal:
                content = personal["payload"]
                ref = fixed["stock_receipt_reference"]
                if not ref and content["stock"] is not None:
                    raise ValueError("research_context_receipt_required")
                if ref != (content["stock"] or {}).get("receipt_reference"):
                    raise ValueError("research_context_receipt_mismatch")
                if any(content["instrument"][k] != selection[k] for k in ("ticker", "market", "exchange")) or (
                    content["analysis_as_of"] is not None
                    and _cutoff(fixed["analysis_as_of"]) != _cutoff(content["analysis_as_of"])
                ):
                    raise ValueError("research_context_scope_mismatch")
                if content["analysis_as_of"] is not None:
                    fixed["analysis_as_of"] = content["analysis_as_of"]
                candidate = self._plan(fixed, personal_context=personal, authenticated_ingress=execute_research,
                                       query_only=query_only)
            else:
                candidate = self._plan(fixed, authenticated_ingress=execute_research, query_only=query_only)
            if query_only:
                return _public_status(candidate, candidate["public"])
            path = self.requests / (selection["request_id"] + ".json")
            try:
                durable_json(path, candidate, exclusive=True)
            except FileExistsError:
                pass
            previous = self.request_record(selection["request_id"])
        if "monitoring_registration" in previous or not _same_research_request(previous, fixed):
            return _response(selection, "REQUEST_CONFLICT")
        return self.status(selection)

    def _plan(self, selection, *, personal_context=None, authenticated_ingress=False, query_only=False,
              freeze_latest=False, admitted_at=None):
        from app.services.vnext_public_capture import target_session
        from scripts.on_demand_research_execution import compile_plan

        now = datetime.now(timezone.utc)
        config = self.policy.get("common_research")
        profile = common_profile(config, selection["market"].lower()) if config is not None else None
        standing = profile is not None and profile.get("authority") == STANDING_RESEARCH
        # An explicit cutoff, including one in private holder context, always stays exact.
        lead = timedelta(seconds=STANDING_IDENTITY_SECONDS) if standing else timedelta(hours=1)
        cutoff = _cutoff(selection["analysis_as_of"]) if selection["analysis_as_of"] else now + lead
        subject = {k: selection[k] for k in SUBJECT[:3]}
        subject.update(market=selection["market"].lower(), analysis_as_of=cutoff.isoformat())
        preview = prepare_research_request(**subject)
        if preview["ticker"] != subject["ticker"]:
            raise ValueError("exact_research_symbol_required")
        catalog, _ = self.catalog_snapshot()
        record = dict(selection=selection, analysis_as_of=subject["analysis_as_of"], execution=None,
                      policy_sha256=digest(encoded(self.policy)))
        if personal_context:
            record.update(personal_context=personal_context, personal_context_state="STORED")
        ref = selection["stock_receipt_reference"]
        stock = None
        if ref:
            if not self.receipt_dir:
                return dict(record, public=_response(selection, "MISSING_SOURCE", missing=["STORED_STOCK_RECEIPT"]))
            try:
                stock = load_handoff_receipt(ref, artifact_dir=self.receipt_dir)
            except FileNotFoundError:
                return dict(record, public=_response(selection, "MISSING_SOURCE", missing=["STORED_STOCK_RECEIPT"]))
            chart = stock_chart_reference(stock, **{k: subject[k] for k in ("ticker","market","analysis_as_of")})
            if _venue(chart["instrument"].get("exchange")) not in {"", subject["exchange"], "KRX" if subject["market"]=="kr" else ""}:
                raise ValueError("stock_exchange_mismatch")
        if personal_context:
            bind_personal_context(private_context_envelope(personal_context), stock, receipt_reference=ref, **subject)
            record["personal_context_state"] = "BOUND"
        latest_standing = standing and not selection["analysis_as_of"]
        if not personal_context and not latest_standing and selection["reuse_existing"] and not selection["request_fresh"]:
            existing = self._reusable(catalog, subject, stock)
            if existing:
                return dict(record, public=_response(selection, "READY", research_reference=existing, missing=[],
                                                     approval_plan=dict(maximum_provider_physical_http={}, model_stages=[],
                                                                        analysis_as_of=subject["analysis_as_of"])))
        if not query_only and (cutoff <= now or cutoff > now + timedelta(hours=1)):
            return dict(record, public=_response(selection, "MISSING_SOURCE",missing=["EXECUTION_WINDOW_REQUIRED"]))
        reference = "MODEL_JOB_" + digest(encoded(selection))[:20].upper()
        if profile is None:
            return dict(record, public=_response(selection, "MISSING_SOURCE", research_reference=reference,
                                                 missing=["COMMON_RESEARCH_SOURCE_POLICY"]))
        if latest_standing and authenticated_ingress and not freeze_latest:
            public = _response(selection, "QUEUED", research_reference=reference, missing=[])
            admitted_at = now.isoformat()
            return dict(record, public=public, analysis_as_of=None, ingress_authority=STANDING_RESEARCH,
                        deferred_at=admitted_at, initial_queue_state=dict(public, queue_approval=dict(
                            contract=QUEUE_APPROVAL, admitted_at=admitted_at, authority=STANDING_RESEARCH)))
        session, _ = target_session(subject["market"], cutoff)
        end = cutoff + timedelta(minutes=25)
        if standing and not query_only:
            if not authenticated_ingress:
                return dict(record, public=_response(selection, "MISSING_SOURCE", research_reference=reference,
                    missing=["AUTHENTICATED_RESEARCH_INGRESS_REQUIRED"]))
            try:
                end = standing_deadline(self.policy, starts=now, cutoff=cutoff, market=subject["market"],
                                        maximum_model_attempts=profile["maximum_model_attempts"], **execution_fields(profile))
            except ValueError as error:
                if str(error) != "standing_research_protected_window_insufficient":
                    raise
                return dict(record, public=_response(selection, "MISSING_SOURCE", research_reference=reference,
                    missing=["PROTECTED_OPERATING_WINDOW_CONFLICT"]))
        preview_start = min(now, cutoff - timedelta(seconds=1)) if query_only else now
        request = dict(subject, run_id=reference, request_id=selection["request_id"], engine_version=COMMON_ENGINE,
                       common_research=config, execution_window=dict(starts_at=preview_start.isoformat(),
                       ends_at=end.isoformat(), completed_session=str(session)))
        if stock:
            request.update(stock_receipt=ref, stock_receipt_dir=str(self.receipt_dir),
                           stock_receipt_sha256=digest(encoded(stock)))
        if personal_context:
            request["research_personal_context"] = private_context_envelope(personal_context)
        plan = compile_plan(request, output=self.runs)
        caps = plan["maximum_provider_physical_http"]
        limits = dict(maximum_provider_physical_http=caps, shared_kiwoom=caps.get("kiwoom", caps.get("Kiwoom", 0)),
                      stock_latest_mcp=0, stock_latest_separate_approval=True, model_stages=plan["model_stages"],
                      model_profile=plan["model_profile"], model_internal_usage=plan["model_internal_usage"],
                      maximum_model_attempts=plan["maximum_model_attempts"], engine_version=COMMON_ENGINE,
                      **execution_fields(plan),
                      execution_window_budget=plan["execution_window_budget"],
                      official_identity_required=True, identity_discovery=plan["identity_discovery"],
                      completed_session=str(session),analysis_as_of=plan["analysis_as_of"],
                      plan_sha256=digest(encoded(plan)))
        if query_only:
            return dict(record, public=_response(selection, "PLANNED", research_reference=reference,
                                                missing=[], approval_plan=limits))
        if standing:
            public = _response(selection, "QUEUED", research_reference=reference, missing=[], approval_plan=limits)
            queue = dict(public, admitted_plan_sha256=limits["plan_sha256"], queue_approval=dict(
                contract=QUEUE_APPROVAL, request_sha256=plan["request_sha256"], admitted_at=admitted_at or now.isoformat(),
                authority=STANDING_RESEARCH))
            return dict(record, execution=request, public=public, initial_queue_state=queue,
                        ingress_authority=STANDING_RESEARCH, **({"deferred_at": admitted_at} if admitted_at else {}))
        return dict(record, execution=request, public=_response(selection, "APPROVAL_REQUIRED",
                    research_reference=reference, missing=[], approval_plan=limits))

    @staticmethod
    def _reusable(catalog, subject, stock):
        candidates=[]
        for ref, entry in catalog["research"].get(subject["ticker"], {}).items():
            try:
                source, model, handoff = load_saved_research(entry, subject["ticker"])
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if source.get("research_context"):
                continue
            if source.get("contract") == COMMON_ENGINE:
                scope = source["request_scope"]
                date = _cutoff(scope["analysis_as_of"])
                requested = _cutoff(subject["analysis_as_of"])
                captured = _cutoff(model["source_proof"]["time_domains"]["business_availability_cutoff"])
                if (all(scope[key] == subject[key] for key in ("ticker", "market", "exchange"))
                        and (date == requested or date < requested and captured <= requested)
                        and (stock is None or stock == handoff)):
                    candidates.append((date, ref))
                continue
            view = source["research_view"]
            exact = f"{subject['exchange']}:{subject['ticker']}"
            ids = {row["original_fact"].get("canonical_security_id") for row in view["valuation"]}
            ids.update(row["original_fields"].get("canonical_security_id") for row in view["financial_observations"])
            ids.update(row.get("content", {}).get("canonical_security_id")
                       for row in view["business_mechanism"]["source_context"])
            date = _cutoff(model["as_of"])
            published_scope = source.get("research_request_scope", {})
            publication_matches = all(published_scope.get(key)==subject[key] for key in ("ticker","market","exchange"))
            if (view["market"] == subject["market"] and (exact in ids or publication_matches)
                    and date <= _cutoff(subject["analysis_as_of"])):
                if stock is None or stock == handoff:
                    candidates.append((date, ref))
        return max(candidates)[1] if candidates else None
