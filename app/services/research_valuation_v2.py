"""Opt-in qualitative use of the existing sealed KR research ratios."""
from copy import deepcopy
from decimal import Decimal, InvalidOperation
import logging
import re

from app.services.provider_native_valuation_snapshot import FIELDS
from app.services.unified_snapshot_contract import digest

PROFILE = "research_valuation_v2"
ANALYSIS_KIND = "research_provider_ratio_qualitative_analysis"
QUALITATIVE_STATES = {
    "ATTRACTIVE": "SUPPORTIVE",
    "MIXED": "NEUTRAL",
    "EXPENSIVE": "BURDENSOME",
    "UNKNOWN": "UNKNOWN",
}
_METRICS = ("PER", "PBR")
_LOG = logging.getLogger(__name__)
_RESERVED_CLAIM = re.compile(
    r"저평가|고평가|상대\s*할인|목표\s*(?:주가|가)|적정\s*(?:주가|가치|가)|내재\s*가치|"
    r"정당\s*PER|PEG|\bROE\b|추정\s*EPS|BUY_NOW|"
    r"현재\s*(?:주가|가)|공식\s*(?:완료\s*)?종가|"
    r"(?:동종(?:사|업계|기업)|업종|비교기업|과거\s*평균|역사적\s*평균)[^.!?]{0,18}(?:보다|대비|비해)[^.!?]{0,16}(?:싸|비싸|낮|높|할인|할증)|"
    r"\b(?:cheap(?:er)?|expensive|discounted|premium)\s+(?:than|relative to|versus)\b|"
    r"\b(?:undervalued|overvalued|fair value|target price|intrinsic value|justified P/E)\b",
    re.IGNORECASE,
)
_UNRESOLVED = re.compile(
    r"미확정|미확인|미발급|미제시|자료\s*부족|결론\s*보류|판단[^,.]{0,18}(?:없|않|유보)|"
    r"(?:판정|판단)(?:이|은)\s*아니|(?:판정|판단|단정|산정|산출|계산)하지\s*않|"
    r"산출[^,.]{0,18}(?:없|않|유보)|근거[^,.]{0,14}(?:없|부족)|not assessed|unavailable|unknown",
    re.IGNORECASE,
)
_PRICE = re.compile(r"\d[\d,.]*\s*(?:만원|억\s*원|원|달러|KRW|USD)|(?:₩|\$|KRW|USD)\s*\d")
_CLAUSE = re.compile(r"(?<=[.!?。])\s+|[;\n]|,(?!\d)|지만|으나|반면|다만|\bbut\b")
_ASSERTION = re.compile(
    r"(?:확정|확인|판정|산정|단정|추정|계산)(?:했|됐|되었|한다|된다)|"
    r"타당하(?:다|고)|(?:원|달러|%)\s*(?:이다|입니다)|"
    r"(?:저평가|고평가|할인|할증)(?:이)?다(?=\W|$)|"
    r"(?:싸|비싸|낮|높)(?:다)?[.!?。]?\s*$|\b(?:is|are)\s+(?:undervalued|overvalued)\b",
    re.IGNORECASE,
)
_PERCENT = re.compile(r"\d\s*%")


def _positive(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() and number > 0 else None


def _ratio_denial(original, observed, ticker, security, detail):
    if not observed:
        return "UNAVAILABLE_SAME_RUN_PROVIDER_FIELD"
    if observed.get("state") != "QUALIFIED_PROVIDER_LATEST_SNAPSHOT":
        return observed.get("state") or "UNAVAILABLE_PROVIDER_FIELD"
    metric = observed.get("metric")
    expected = FIELDS["kiwoom"].get(metric)
    if (
        observed.get("provider") != "kiwoom" or observed.get("api_id") != "ka10001"
        or (observed.get("provider_field"), observed.get("metric_semantic")) != expected
        or observed.get("requested_security_id") != ticker or observed.get("returned_security_id") != ticker
        or observed.get("canonical_security_id") != security.get("canonical_security_id")
        or observed.get("security_identity_receipt", {}).get("status") != "QUALIFIED_EXACT_SECURITY"
    ):
        return "UNAVAILABLE_SECURITY_IDENTITY"
    if (
        observed.get("display_eligible") is not True or observed.get("overall_direction_use") is not False
        or observed.get("same_session_recomputation") is not False
        or not observed.get("raw_field_present")
    ):
        return "UNAVAILABLE_SOURCE_PERMISSION"
    if (
        detail.get("provider") != "kiwoom" or detail.get("http_status") != 200
        or detail.get("run_id") != observed.get("run_id")
        or detail.get("source_sha256") != observed.get("raw_sha256")
        or digest(detail) != observed.get("source_receipt_sha256")
    ):
        return "UNAVAILABLE_ORIGINAL_FIELD_BINDING"
    if _positive(observed.get("value")) is None or _positive(observed.get("raw_field")) != _positive(observed.get("value")):
        return "UNAVAILABLE_PROVIDER_FIELD"
    if not original or original.get("original_fact") != observed or _positive(original.get("value")) != _positive(observed["value"]):
        return "UNAVAILABLE_ORIGINAL_FIELD_BINDING"
    if original.get("standalone_direction_grant") is not False or original.get("current_price_grant") is not False:
        return "UNAVAILABLE_SOURCE_PERMISSION"
    return None


def apply_research_valuation(view, capture):
    """Derive permissions for a separate dated view from an original archive replay.

    The caller supplies a completed replay of the existing FileCaptureArchive
    boundary. The original research view and both provider records remain intact.
    """
    result = deepcopy(view)
    ticker = result["ticker"]
    security = (capture or {}).get("security", {})
    kr = result["market"].upper() == "KR"
    bound = bool(capture and kr and re.fullmatch(r"[0-9]{6}", ticker)
        and capture.get("scope") == "RESEARCH_ONLY" and capture.get("delivery") == "NO_SEND"
        and all(capture.get(k) is False for k in ("active", "production_eligible", "current_price_qualified", "direction_allowed"))
        and security.get("ticker") == ticker and security.get("country") == "KR"
        and security.get("exchange") in {"KOSPI", "KOSDAQ"}
        and security.get("canonical_security_id") == f'{security["exchange"]}:{ticker}')
    if not kr:
        return result, dict(scope="OUTSIDE_KR_RESEARCH_POLICY", state="NOT_APPLICABLE", fields={})
    if capture and not bound:
        archive_denial = "UNAVAILABLE_SECURITY_IDENTITY_OR_SCOPE"
    elif not capture:
        archive_denial = "UNAVAILABLE_ORIGINAL_CAPTURE"
    else:
        archive_denial = None

    corp_code = security.get("corp_code") or ""
    issuers = {corp_code, f"DART:{corp_code}"} if re.fullmatch(r"[0-9]{8}", corp_code) else set()
    financial = [row for row in result["financial_observations"]
                 if row["original_fields"].get("source_ticker") == ticker
                 and row["original_fields"].get("issuer_id") in issuers]
    business = [row for row in result["business_mechanism"]["source_context"] if row.get("ticker") == ticker]
    detail = (capture or {}).get("detail_receipt", {})
    comparisons = [r for r in financial if r["role"] == "QUANTITATIVE_COMPARISON"]
    company_refs = [r["original_ref"] for r in financial if r["role"] != "EXCLUDED"]
    rows = []
    fields = {}
    for metric in _METRICS:
        old = [r for r in result["valuation"] if r.get("metric") == metric]
        new = [r for r in (capture or {}).get("metrics", []) if r.get("metric") == metric]
        prior = old[0] if len(old) == 1 else None
        observed = new[0] if len(new) == 1 else None
        denial = archive_denial or _ratio_denial(prior, observed, ticker, security, detail)
        field = dict(state=denial or "QUALIFIED_PROVIDER_LATEST_SNAPSHOT",
                     research_valuation_analysis_eligible=not denial, source_locator=None)
        if not denial:
            prior["research_valuation_analysis_eligible"] = True
            rows.append(prior)
            field["source_locator"] = prior["source_locator"]
        fields[metric] = field
    eligible = [row["source_locator"] for row in rows]
    evaluable = bool(eligible and comparisons and business)
    # Rejected fields cannot remain numeric/directional evidence in the new view.
    result["valuation"] = rows
    status = dict(scope="RESEARCH_ONLY", state="ANALYSIS_ENABLED" if evaluable else "INSUFFICIENT_EVIDENCE",
        fields=fields, ratio_refs=eligible, economic_refs=company_refs if evaluable else [],
        qualitative_state_map=QUALITATIVE_STATES, new_judgment=None, price_current=False,
        relative_undervaluation="UNCONFIRMED", fair_value="NOT_ISSUED", target_price="NOT_ISSUED",
        overall_direction_use=False, production_eligible=False, NO_SEND=True)
    result[PROFILE] = status
    return result, status


def validate_qualitative_valuation(result, policy):
    """Keep qualitative judgment bound to ratio and company evidence."""
    cell = result["valuation"]
    if cell["state"] != "UNKNOWN":
        refs = set(cell["refs"])
        if (policy["state"] != "ANALYSIS_ENABLED" or not refs.intersection(policy["ratio_refs"])
                or not refs.intersection(policy["economic_refs"])):
            raise ValueError("research_valuation_requires_ratio_and_company_evidence")
    for axis in ("valuation", "overall", "newbuyer", "holder_virtual"):
        for clause in _CLAUSE.split(result[axis]["statement"]):
            terms = list(_RESERVED_CLAIM.finditer(clause))
            for term, next_term in zip(terms, [*terms[1:], None]):
                end = next_term.start() if next_term else len(clause)
                claim = clause[term.start():end]
                limitation = _UNRESOLVED.search(claim, len(term.group()))
                assertion = _ASSERTION.search(claim)
                percent_before_term = clause[:term.start()].rstrip().endswith("%")
                concrete = (_PRICE.search(claim) or _PERCENT.search(claim)
                            or percent_before_term or term.group() == "BUY_NOW")
                # A limitation on a later claim cannot clear an earlier assertion.
                if (assertion and (not limitation or assertion.start() < limitation.start())
                        or concrete and not limitation):
                    raise ValueError("research_valuation_unsupported_relative_or_price_claim")
                if not _UNRESOLVED.search(clause, term.end()):
                    _LOG.warning("research_valuation_ambiguous_claim axis=%s", axis)
