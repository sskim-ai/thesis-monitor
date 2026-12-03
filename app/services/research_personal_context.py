"""Private Stock interpretation and holder scenario contract, separate from the V1 receipt."""

from datetime import datetime, timezone
from decimal import Decimal
import json
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.services.dated_research_model import digest, encoded
from app.services.on_demand_research import _venue


CONTEXT_VERSION = "TM_RESEARCH_CONTEXT_V1"
CONTEXT_MAX_BYTES = 48 * 1024
CONTEXT_ERRORS = frozenset({
    "invalid_research_context", "research_context_too_large", "research_context_receipt_required",
    "research_context_scope_mismatch", "research_context_receipt_mismatch", "research_context_evidence_mismatch",
    "research_context_binding_changed",
})


def _instant(value):
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError("research_context_timestamp_requires_timezone")
    return result.astimezone(timezone.utc).isoformat()


def _amount(value):
    return format(Decimal(value).normalize(), "f")


def _text(value):
    if not value.strip():
        raise ValueError("research_context_text_required")
    return value


def _unique(values):
    if len(set(values)) != len(values):
        raise ValueError("research_context_duplicate_evidence")
    return values


ShortText = Annotated[str, Field(min_length=1, max_length=200), AfterValidator(_text)]
Note = Annotated[str, Field(min_length=1, max_length=8192), AfterValidator(_text)]
Timestamp = Annotated[str, Field(min_length=1, max_length=64), AfterValidator(_instant)]
Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
ReceiptName = Annotated[str, Field(max_length=160, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.~\-]*\.json$")]
Amount = Annotated[str, Field(pattern=r"^-?(0|[1-9]\d{0,14})(\.\d{1,8})?$"), AfterValidator(_amount)]
Evidence = Annotated[list[ShortText], Field(max_length=128), AfterValidator(_unique)]


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Instrument(Closed):
    ticker: Annotated[str, Field(pattern=r"^(?:[0-9]{6}|[A-Za-z][A-Za-z0-9.\-]{0,11})$"), AfterValidator(str.upper)]
    market: Literal["KR", "US"]
    exchange: Annotated[str, Field(min_length=1, max_length=16), AfterValidator(_venue), AfterValidator(_text)]
    currency: Literal["KRW", "USD"]
    share_basis: Literal["TRADED_SECURITY"]


class Stock(Closed):
    receipt_reference: ReceiptName
    handoff_sha256: Hash
    evidence_ids: Evidence


class SuppliedAmount(Closed):
    status: Literal["KNOWN", "EXAMPLE", "UNKNOWN"]
    value: Amount | None
    provided_at: Timestamp | None = None

    @model_validator(mode="after")
    def check_status(self):
        if (self.status == "UNKNOWN") != (self.value is None):
            raise ValueError("research_context_value_status_mismatch")
        return self


class SuppliedText(Closed):
    status: Literal["KNOWN", "EXAMPLE", "UNKNOWN"]
    value: ShortText | None
    provided_at: Timestamp | None = None

    @model_validator(mode="after")
    def check_status(self):
        if (self.status == "UNKNOWN") != (self.value is None):
            raise ValueError("research_context_value_status_mismatch")
        return self


class UserInputs(Closed):
    average_cost: SuppliedAmount | None = None
    quantity: SuppliedAmount | None = None
    available_cash: SuppliedAmount | None = None
    portfolio_weight_pct: SuppliedAmount | None = None
    maximum_loss: SuppliedAmount | None = None
    realized_pnl: SuppliedAmount | None = None
    observed_price: SuppliedAmount | None = None
    comparison_price: SuppliedAmount | None = None
    holding_period: SuppliedText | None = None
    risk_tolerance: SuppliedText | None = None

    @model_validator(mode="after")
    def check_limits(self):
        for name in ("average_cost", "quantity", "available_cash", "portfolio_weight_pct", "maximum_loss",
                     "observed_price", "comparison_price"):
            field = getattr(self, name)
            if field is not None and field.value is not None:
                value = Decimal(field.value)
                if value < 0 or (name in ("average_cost", "observed_price", "comparison_price") and value == 0):
                    raise ValueError("research_context_nonpositive_amount")
                if name == "portfolio_weight_pct" and value > 100:
                    raise ValueError("research_context_percent_out_of_range")
        return self


class SupportingNote(Closed):
    summary: Note
    evidence_ids: Evidence


class Analysis(Closed):
    actor: ShortText
    version: ShortText
    summary: Note
    positive_evidence: Annotated[list[SupportingNote], Field(max_length=24)]
    counter_evidence: Annotated[list[SupportingNote], Field(max_length=24)]


class CurrentChoice(Closed):
    action: Literal["HOLD", "ADD", "REDUCE"]
    reason: Note
    quantity: Amount | None = None
    evidence_ids: Evidence = Field(default_factory=list)

    @model_validator(mode="after")
    def check_quantity(self):
        if self.quantity is not None and (Decimal(self.quantity) <= 0 or self.action == "HOLD"):
            raise ValueError("research_context_invalid_trade_quantity")
        return self


class FutureScenario(Closed):
    action: Literal["ADD", "REDUCE"]
    condition: Note
    unfilled: Note
    failed_before_fill: Note
    assumed_price: Amount | None = None
    assumed_quantity: Amount | None = None
    invalidation: Amount | None = None
    target: Amount | None = None
    available_cash_at_fill: Amount | None = None
    horizon: ShortText | None = None
    evidence_ids: Evidence = Field(default_factory=list)

    @model_validator(mode="after")
    def check_amounts(self):
        for value in (self.assumed_price, self.assumed_quantity, self.invalidation, self.target):
            if value is not None and Decimal(value) <= 0:
                raise ValueError("research_context_nonpositive_assumption")
        if self.available_cash_at_fill is not None and Decimal(self.available_cash_at_fill) < 0:
            raise ValueError("research_context_negative_cash_assumption")
        return self


class PersonalContext(Closed):
    version: Literal["TM_RESEARCH_CONTEXT_V1"]
    analysis_as_of: Timestamp | None = None
    instrument: Instrument
    stock: Stock | None = None
    user_inputs: UserInputs
    independent_analysis: Analysis | None = None
    current_choices: Annotated[list[CurrentChoice], Field(max_length=24)]
    future_scenarios: Annotated[list[FutureScenario], Field(max_length=24)]

    @model_validator(mode="after")
    def check_citations_and_times(self):
        analysis = self.independent_analysis
        notes = (*analysis.positive_evidence, *analysis.counter_evidence) if analysis else ()
        sections = (*notes, *self.current_choices, *self.future_scenarios)
        admitted = set(self.stock.evidence_ids) if self.stock else set()
        if any(set(section.evidence_ids) - admitted for section in sections):
            raise ValueError("research_context_unpinned_citation")
        as_of = datetime.fromisoformat(self.analysis_as_of) if self.analysis_as_of else None
        for name in UserInputs.model_fields:
            field = getattr(self.user_inputs, name)
            if as_of and field and field.provided_at and datetime.fromisoformat(field.provided_at) > as_of:
                raise ValueError("research_context_position_after_cutoff")
        return self


def _unique_pairs(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("invalid_research_context")
    return result


def _normalize(payload):
    try:
        normalized = PersonalContext.model_validate(payload).model_dump(exclude_unset=True)
        for name in ("analysis_as_of", "stock", "independent_analysis"):
            normalized.setdefault(name, None)
        canonical = encoded(normalized)
    except (ValidationError, UnicodeError, TypeError, ValueError, RecursionError):
        raise ValueError("invalid_research_context") from None
    if len(canonical) > CONTEXT_MAX_BYTES:
        raise ValueError("research_context_too_large")
    return {"sha256": digest(canonical), "payload": normalized}


def parse_personal_context(raw_json):
    try:
        raw = raw_json.encode("utf-8")
    except (AttributeError, UnicodeError):
        raise ValueError("invalid_research_context") from None
    if not 0 < len(raw) <= CONTEXT_MAX_BYTES:
        raise ValueError("research_context_too_large")
    try:
        supplied = json.loads(raw, object_pairs_hook=_unique_pairs)
    except (ValueError, RecursionError):
        raise ValueError("invalid_research_context") from None
    return {"raw_json": raw_json, "raw_sha256": digest(raw), **_normalize(supplied)}


def private_context_envelope(context):
    return {key: context[key] for key in ("sha256", "payload")}


def bind_personal_context(envelope, receipt, *, ticker, market, exchange, analysis_as_of, receipt_reference):
    """Check the exact admitted receipt and interpretative scope without granting source authority."""
    if not isinstance(envelope, dict) or set(envelope) != {"sha256", "payload"} or envelope != _normalize(envelope["payload"]):
        raise ValueError("research_context_binding_changed")
    payload = envelope["payload"]
    context_instrument = payload["instrument"]
    cutoff = _instant(analysis_as_of)
    if ((context_instrument["ticker"], context_instrument["market"], context_instrument["exchange"])
            != (ticker.upper(), market.upper(), _venue(exchange))
            or payload["analysis_as_of"] not in (None, cutoff)
            or context_instrument["currency"] != ("KRW" if market.upper() == "KR" else "USD")
            or any(entry and entry.get("provided_at") and _instant(entry["provided_at"]) > cutoff
                   for entry in payload["user_inputs"].values())):
        raise ValueError("research_context_scope_mismatch")
    stock = payload["stock"]
    if stock is None:
        if receipt is not None or receipt_reference is not None:
            raise ValueError("research_context_receipt_mismatch")
        return
    if receipt is None:
        raise ValueError("research_context_receipt_required")
    handoff = receipt["handoff"]
    instrument = handoff["instrument"]
    exchanges = {"", context_instrument["exchange"]}
    if market.upper() == "KR":
        exchanges.add("KRX")
    if (stock["receipt_reference"] != receipt_reference or stock["handoff_sha256"] != digest(encoded(handoff))
            or _venue(instrument.get("exchange")) not in exchanges
            or any(context_instrument[field] != instrument[original] for field, original in
                   (("ticker", "symbol"), ("market", "market"), ("currency", "currency")))):
        raise ValueError("research_context_receipt_mismatch")
    evidence_ids = {row["evidence_id"] for row in handoff["evidence"]}
    if set(stock["evidence_ids"]) - evidence_ids:
        raise ValueError("research_context_evidence_mismatch")
