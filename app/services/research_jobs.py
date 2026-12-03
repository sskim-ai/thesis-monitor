"""Private research request handoff and runtime reads of the existing Catalog format."""
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import stat

from app.services.dated_research_model import digest, encoded, stock_chart_reference
from app.services.on_demand_research import _cutoff, _venue, prepare_research_request
from app.services.research_artifact_budget import plain_path
from app.services.stock_chart_handoff import load_handoff_receipt
from app.services.stock_chart_saved_research import load_saved_research, read_pinned, saved_ticker_research
from app.services.unified_run_artifacts import durable_json


REQUEST_ID = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"
SUBJECT = ("ticker", "market", "exchange", "request_id")
REUSED_SELECTION = ("analysis_as_of", "stock_receipt_reference", "reuse_existing", "request_fresh")
PRIVATE_JSON_LIMIT = 2 * 1024**2


def private_file(path):
    path = plain_path(path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or not 0 < info.st_size <= PRIVATE_JSON_LIMIT):
            raise ValueError("invalid_private_research_file")
        raw = source.read(PRIVATE_JSON_LIMIT + 1)
        if len(raw) > PRIVATE_JSON_LIMIT:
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
        return json.loads(private_file(self.requests / (request_id + ".json")))

    def read_state(self, record):
        selection = record["selection"]
        try:
            state = json.loads(private_file(self.states / (selection["request_id"] + ".json")))
        except FileNotFoundError:
            return record["public"]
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
        if result["status"] == "READY":
            reference = result["research_reference"]
            catalog, _ = self.catalog_snapshot()
            if saved_ticker_research(catalog, ticker=subject["ticker"], research_reference=reference)["status"] != "RESEARCH_RESULT_READY":
                return _response(subject, "UNAVAILABLE", research_reference=reference, missing=["SEALED_RESEARCH_RESULT"])
        if record["execution"] and result["status"] in {"APPROVAL_REQUIRED","QUEUED","RUNNING"}:
            point = ("analysis_as_of" if result["status"] == "APPROVAL_REQUIRED"
                     and not record["execution"].get("citation_recovery") else "ends_at")
            execution = record["execution"]
            end = execution["analysis_as_of"] if point=="analysis_as_of" else execution["execution_window"][point]
            if datetime.now(timezone.utc) >= _cutoff(end):
                return _response(subject, "FAILED", research_reference=result["research_reference"], missing=["EXECUTION_WINDOW_EXPIRED"])
        return {k: v for k, v in result.items() if k != "admitted_plan_sha256"}

    def request(self, args):
        selection = _selection(args)
        fixed = {**selection, **{k: args.get(k) for k in REUSED_SELECTION}}
        fixed.update(reuse_existing=args.get("reuse_existing", True), request_fresh=args.get("request_fresh", False))
        # Intent selects the remote interaction. It never changes or authorizes the frozen research request.
        try:
            previous = self.request_record(selection["request_id"])
        except FileNotFoundError:
            previous = None
        if previous is None:
            candidate = self._plan(fixed)
            path = self.requests / (selection["request_id"] + ".json")
            try:
                durable_json(path, candidate, exclusive=True)
            except FileExistsError:
                pass
            previous = self.request_record(selection["request_id"])
        if previous["selection"] != fixed:
            return _response(selection, "REQUEST_CONFLICT")
        return self.status(selection)

    def _plan(self, selection):
        from app.services.vnext_public_capture import target_session
        from scripts.on_demand_research_execution import compile_plan

        now = datetime.now(timezone.utc)
        # Freeze one hour for pending local consent. The explicit caller cutoff, when supplied, stays exact.
        cutoff = _cutoff(selection["analysis_as_of"]) if selection["analysis_as_of"] else now + timedelta(hours=1)
        subject = {k: selection[k] for k in SUBJECT[:3]}
        subject.update(market=selection["market"].lower(), analysis_as_of=cutoff.isoformat())
        preview = prepare_research_request(**subject)
        if preview["ticker"] != subject["ticker"]:
            raise ValueError("exact_research_symbol_required")
        catalog, _ = self.catalog_snapshot()
        record = dict(selection=selection, execution=None, policy_sha256=digest(encoded(self.policy)))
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
        if selection["reuse_existing"] and not selection["request_fresh"]:
            existing = self._reusable(catalog, subject, stock)
            if existing:
                return dict(record, public=_response(selection, "READY", research_reference=existing, missing=[],
                                                     approval_plan=dict(maximum_provider_physical_http={}, model_stages=[])))
        if cutoff <= now or cutoff > now + timedelta(hours=1):
            return dict(record, public=_response(selection, "MISSING_SOURCE",missing=["EXECUTION_WINDOW_REQUIRED"]))
        if self.archive:
            preview = prepare_research_request(**subject, company_archive=self.archive)
        session, _ = target_session(subject["market"], cutoff)
        reference = "MODEL_JOB_" + digest(encoded(selection))[:20].upper()
        request = dict(subject, run_id=reference, execution_window=dict(starts_at=now.isoformat(),
                       ends_at=(cutoff + timedelta(minutes=25)).isoformat(), completed_session=str(session)))
        if stock:
            request.update(stock_receipt=ref, stock_receipt_dir=str(self.receipt_dir),
                           stock_receipt_sha256=digest(encoded(stock)))
        # The existing original archive is used as a whole only if it already has eligible model inputs.
        preserved = preview["model_input"] is not None
        if preserved:
            request["company_archive"] = self.archive
        elif subject["market"]=="kr":
            request.update(live_sources=["financials","business","valuation","ohlcv"],business_from_selected_filing=True)
            issuer_map=self.policy.get("retained_dart_issuer_map")
            if issuer_map and _cutoff(issuer_map["captured_at"])<=cutoff:
                issuer=_issuer_index(issuer_map["path"],issuer_map["sha256"]).get(subject["ticker"],[])
                if len(issuer)==1:
                    request.update(retained_dart_issuer_map=issuer_map, expected_issuer=issuer[0])
        else:
            request["live_sources"]=["financials","valuation","ohlcv"]
        if model := self.policy.get("model_binary"):
            request["model_binary"] = model
        plan = compile_plan(request, output=self.runs)
        caps = plan["maximum_provider_physical_http"]
        limits = dict(maximum_provider_physical_http=caps, shared_kiwoom=caps.get("Kiwoom",0),
                      stock_latest_mcp=0, stock_latest_separate_approval=True, model_stages=plan["model_stages"],
                      model_profile=plan["model_profile"], model_internal_usage=plan["model_internal_usage"],retry=0,
                      completed_session=str(session),analysis_as_of=plan["analysis_as_of"],
                      plan_sha256=digest(encoded(plan)))
        missing = [name.upper() for name in plan["live_sources"]]
        if preserved:
            missing = [name.upper() for name in ("financials","business","valuation","ohlcv","thesis_sr")
                       if preview["sources"][name]["status"] == "MISSING_SOURCE"]
        if plan["identity_collection_in_this_run"] or plan["approval_requires_official_identity"]:
            missing.insert(0,"OFFICIAL_LISTING_PROFILE")
        if not stock:
            missing.append("OPTIONAL_STOCK_REFERENCE")
        status = "APPROVAL_REQUIRED"
        if subject["market"]=="us" and not preserved:
            status="UNSUPPORTED"
            missing.extend(["US_OFFICIAL_IDENTITY_AND_SEC_ARCHIVE"])
        elif plan["approval_requires_official_identity"] or not model:
            status="MISSING_SOURCE"
            if not model:
                missing.append("EXISTING_MODEL_CLI")
        return dict(record, execution=request if status=="APPROVAL_REQUIRED" else None,
                    public=_response(selection,status,research_reference=reference,missing=missing,approval_plan=limits))

    @staticmethod
    def _reusable(catalog, subject, stock):
        candidates=[]
        for ref, entry in catalog["research"].get(subject["ticker"], {}).items():
            try:
                source, model, handoff = load_saved_research(entry, subject["ticker"])
            except (OSError, ValueError, KeyError, TypeError):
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
