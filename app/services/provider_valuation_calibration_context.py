"""Provider snapshots belong to B calibration, never business direction refs."""

from copy import deepcopy
import re
from typing import Literal

from pydantic import model_validator

from app.services.current_fresh_valuation import valuation_numeric_bindings
from app.services.unavailable_price_valuation import parse_view
from app.services.provider_native_valuation_snapshot import (
    FORWARD_FY1_QUALIFIED, FORWARD_QUALIFIED, ProviderNativeForwardValuationSnapshot,
    forward_horizon_metadata,
)
from app.services.unified_snapshot_contract import ContractModel, digest
from app.services.provider_valuation_economic_qualification import (
    decision_for, eligible_context_refs, validate_context_row,
)

CONTRACT = "provider-valuation-calibration-context-v1"
PROMPT = """The valuation_context block contains atomic provider-latest snapshots, not
same-session recomputation and not a fair-value or discount model. Unknown metric
dates remain unknown. Use it only as additional NewBuyer/Holder valuation context.
Record any selected qualified snapshot refs in new_buyer_valuation_refs or
holder_valuation_refs, separate from business-risk/support refs. Empty is allowed.
Unavailable metrics have no numeric ref. Do not infer fPER, ADR conversion,
fundamental discount or a price target from these multiples alone. Existing
axis capability, risk severity and range policy still govern allowed decisions.
Core and A do not receive this block. Overall rationale, directional refs and
directional score must use business evidence only, never these valuation refs.
Do not repeat exact snapshot numbers in rationale: the bound Valuation renderer
owns numeric display. Never present retrieval time as metric-as-of."""
PROMPT += """
FORWARD_PE is Finnhub's atomic forwardPE snapshot, not a FY1 EPS owner.
Its forward_horizon_state is authoritative: UNSPECIFIED must never be called
FY1, NTM, next-year P/E or fPER(FY1). Do not reconstruct implied EPS or reprice
the ratio. No universal cheap/expensive threshold creates a business verdict.
Use the provided display_label and provider snapshot caveats."""
PROMPT += """
If horizon_authority is USER_AUTHORIZED_PRODUCT_POLICY, fPER(FY1) is the
Thesis Monitor product interpretation, not a reproduced Finnhub field definition.
Preserve canonical_horizon, horizon_policy and the unknown provider_horizon.
Do not claim Finnhub documented FY1 or owns an EPS denominator. This product
policy grants no additional Overall/Core/A or business-direction authority."""
ECONOMIC_QUALIFICATION_PROMPT = """
When an economic_qualification marks a metric REFERENCE_ONLY_UNRESOLVED_CONFLICT,
its original number remains display/reference evidence only. Do not select that
ref for either axis or use it to infer cheapness, attractiveness or holding support.
Explain its stated limitation when relevant. A diagnostic quote/denominator quotient
does not establish an arithmetic error, a corrected ratio or a same-period basis.
Other independently qualified metrics remain available."""
VALUATION_TERMS = re.compile(
    r"(?<![A-Za-z])(?:(?:(?P<current>\uD604\uC7AC\uAC00(?:\s*\uAE30\uC900)?)"
    r"|(?P<research>(?:KIS\s+)?\uB9AC\uC11C\uCE58(?:\s*\uAE30\uC900)?))\s+)?"
    r"(?:(?P<FORWARD_PE>Forward\s+(?:PER|P/E)"
    r"|\uC120\uD589\s*(?:PER|P/E|\uC8FC\uAC00\uC218\uC775\uBE44\uC728))"
    r"|(?P<fPER>FY1\s+(?:PER|P/E)|fPER(?![A-Za-z])(?:\s*\(\s*FY1\s*\))?))(?![A-Za-z])"
    r"|(?P<PER>(?<![A-Za-z])(?:PER|P/E)(?![A-Za-z])|\uC8FC\uAC00\uC218\uC775\uBE44\uC728)"
    r"|(?P<PBR>(?<![A-Za-z])(?:PBR|P/B)(?![A-Za-z])|\uC8FC\uAC00\uC21C\uC790\uC0B0\uBE44\uC728)", re.I
)


def valuation_mentions(text):
    """Return each non-overlapping metric with its explicit KR basis, if any."""
    return {
        (match.lastgroup, "CURRENT_FY1_FPER" if match["current"] else
         "RESEARCH_FY1_PER" if match["research"] else None)
        for match in VALUATION_TERMS.finditer(text)
    }


class ValuationCalibrationContext(ContractModel):
    contract: Literal["provider-valuation-calibration-context-v1"] = CONTRACT
    ticker: str
    run_id: str
    security_id: str
    valuation_view_sha256: str
    metric_states: tuple[dict, ...]
    facts: dict
    overall_direction_use: Literal[False] = False
    allowed_axes: tuple[Literal["NEW_BUYER", "HOLDER"], ...] = ("NEW_BUYER", "HOLDER")
    context_sha256: str

    @model_validator(mode="after")
    def bound(self):
        if self.context_sha256 != digest(self.model_dump(mode="json", exclude={"context_sha256"})):
            raise ValueError("valuation_context_hash_mismatch")
        if [r["metric"] for r in self.metric_states] not in (
                ["PER", "PBR", "fPER"], ["PER", "PBR", "FORWARD_PE"]):
            raise ValueError("valuation_metric_triplet_required")
        expected = {r["fact_ref"] for r in self.metric_states if r["fact_ref"] is not None}
        if expected != set(self.facts):
            raise ValueError("valuation_context_fact_set_mismatch")
        for row in self.metric_states:
            validate_context_row(row, self.facts.get(row['fact_ref']))
            qualified_states = ({FORWARD_QUALIFIED, FORWARD_FY1_QUALIFIED}
                                if row['metric'] == 'FORWARD_PE'
                                else {"QUALIFIED_PROVIDER_LATEST_SNAPSHOT"})
            if row["state"] not in qualified_states and (
                row["value"] is not None or row["fact_ref"] is not None
            ):
                raise ValueError("valuation_unavailable_value_leak")
            if row['metric'] == 'FORWARD_PE':
                if any(row.get(k) != v for k, v in forward_horizon_metadata().items()):
                    raise ValueError('valuation_forward_horizon_label_unowned')
                if row['fact_ref'] is not None:
                    fact = self.facts[row['fact_ref']]['fact']
                    snapshot = ProviderNativeForwardValuationSnapshot.model_validate(fact['provider_snapshot'])
                    if (not snapshot.display_eligible or snapshot.snapshot_sha256 != row['snapshot_sha256']
                            or snapshot.state != row['state'] or fact['fact_id'] != row['fact_ref']
                            or snapshot.value != row['value']
                            or snapshot.run_id != self.run_id or snapshot.canonical_security_id != self.security_id
                            or fact['fields'] != {'forward_pe': snapshot.value}):
                        raise ValueError('valuation_forward_owner_binding')
                    if any(row.get(field) != getattr(snapshot, field) for field in (
                            'forward_horizon_state', 'provider_horizon', 'estimate_basis',
                            'provider_definition', 'display_label', 'canonical_horizon',
                            'horizon_authority', 'horizon_policy')):
                        raise ValueError('valuation_forward_horizon_label_unowned')
        if any(f["fact"]["overall_direction_use"] is not False for f in self.facts.values()):
            raise ValueError("valuation_direction_permission_leak")
        return self


def calibration_context(view):
    view = parse_view(view)
    bindings = valuation_numeric_bindings(view)
    rows, facts = [], {}
    for metric in view.metrics:
        native = metric.native_snapshot
        qualified = native is not None and native.display_eligible
        ref = bindings[metric.metric]["fact"]["fact_id"] if qualified else None
        if ref:
            facts[ref] = bindings[metric.metric]
        rows.append(
            dict(
                metric=metric.metric,
                state=native.state if native else "UNAVAILABLE_SOURCE_AUTHORITY",
                value=metric.value if qualified else None,
                fact_ref=ref,
                provider=native.provider if native else None,
                provider_field=native.provider_field if native else None,
                retrieval_timestamp=native.retrieval_timestamp.isoformat() if native else None,
                metric_asof=native.metric_asof.isoformat()
                if native and native.metric_asof
                else None,
                caveats=list(native.caveats) if native else [metric.denial_reason],
                snapshot_sha256=native.snapshot_sha256 if native else None,
                overall_direction_use=False,
            )
        )
        if isinstance(native, ProviderNativeForwardValuationSnapshot):
            rows[-1].update(forward_horizon_state=native.forward_horizon_state,
                            display_label=native.display_label, provider_definition=native.provider_definition,
                            provider_horizon=native.provider_horizon, estimate_basis=native.estimate_basis,
                            canonical_horizon=native.canonical_horizon,
                            horizon_authority=native.horizon_authority, horizon_policy=native.horizon_policy)
        qualification = decision_for(view, metric.metric)
        if qualification is not None:
            rows[-1].update(judgment_eligible=qualification['judgment_eligible'],
                            economic_qualification=qualification)
    values = dict(
        ticker=view.ticker,
        run_id=view.run_id,
        security_id=view.security_id,
        valuation_view_sha256=digest(view.model_dump(mode="json")),
        metric_states=tuple(rows),
        facts=facts,
    )
    canonical = ValuationCalibrationContext.model_construct(**values, context_sha256="").model_dump(
        mode="json", exclude={"context_sha256"}
    )
    return ValuationCalibrationContext.model_validate(
        dict(canonical, context_sha256=digest(canonical))
    ).model_dump(mode="json")


def with_axis_refs(schema, context):
    """Separate optional calibration refs; existing business capabilities unchanged."""
    context = parse_context(context)
    result = deepcopy(schema)
    refs = sorted(eligible_context_refs(context))
    for axis in ("holder", "new_buyer"):
        for branch in result["properties"][axis + "_axis"]["anyOf"]:
            field = axis + "_valuation_refs"
            branch["properties"][field] = dict(
                type="array",
                items=dict(type="string", enum=refs) if refs else dict(type="string"),
                minItems=0,
                maxItems=len(refs),
                uniqueItems=True,
            )
            branch["required"].append(field)
    return result


def require_direction_isolation(value):
    if isinstance(value, dict):
        if "valuation_context" in value or "provider_reference_context" in value:
            raise ValueError("valuation_directional_input_leak")
        for child in value.values():
            require_direction_isolation(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            require_direction_isolation(child)
    elif isinstance(value, str) and any(prefix in value for prefix in ("current-valuation:", "kr-forward-valuation:", "native-reference:")):
        raise ValueError("valuation_directional_ref_leak")


def validate_calibration_output(raw, context):
    if context.get('contract') == 'kr-fy1-valuation-calibration-context-v1':
        from app.services.kr_forward_valuation_context import validate_output
        return validate_output(raw, context)
    context = ValuationCalibrationContext.model_validate(context)
    require_direction_isolation(raw["overall"])
    if VALUATION_TERMS.search(raw["overall"]["overall_reason"]):
        raise ValueError("valuation_overall_reason_scope")
    audit = {}
    for axis in ("holder", "new_buyer"):
        row = raw[axis + "_axis"]
        field = axis + "_valuation_refs"
        refs = row[field]
        if (
            not isinstance(refs, list)
            or len(refs) != len(set(refs))
            or not set(refs) <= eligible_context_refs(context)
        ):
            raise ValueError("valuation_axis_ref_not_owned")
        rest = {k: v for k, v in row.items() if k != field}
        require_direction_isolation(rest)
        mentioned = {metric for metric, _ in valuation_mentions(row[axis + "_reason"])}
        qualified = {
            r["metric"]: r["fact_ref"] for r in context.metric_states
            if r["fact_ref"] is not None and r.get('judgment_eligible', True)
        }
        forward = next((r for r in context.metric_states if r['metric'] == 'FORWARD_PE'), None)
        if forward and forward.get('canonical_horizon') == 'FY1':
            if 'fPER' in mentioned:
                mentioned.add('FORWARD_PE')
        # Unavailable metrics cannot supply refs. A different qualified multiple
        # must not turn a truthful missing-metric caution into a binding error.
        required = {ref for metric, ref in qualified.items() if metric in mentioned}
        if not required <= set(refs):
            raise ValueError("valuation_reason_requires_axis_ref")
        audit[axis] = refs
    return dict(
        status="PASS",
        context_sha256=context.context_sha256,
        selected_refs=audit,
        overall_direction_use=False,
        business_capabilities_modified=False,
    )


def parse_context(context):
    if context.get('contract') == 'kr-fy1-valuation-calibration-context-v1':
        from app.services.kr_forward_valuation_context import KrValuationCalibrationContext
        return KrValuationCalibrationContext.model_validate(context)
    return ValuationCalibrationContext.model_validate(context)


def context_prompt(contexts):
    qualification = any(any('economic_qualification' in row for row in
                            c.get('valuation_context', {}).get('metric_states', ()))
                        for c in contexts.values())
    extra = '\n' + ECONOMIC_QUALIFICATION_PROMPT if qualification else ''
    if any(c.get('valuation_context',{}).get('contract') == 'kr-fy1-valuation-calibration-context-v1'
           for c in contexts.values()):
        from app.services.kr_forward_valuation_context import PROMPT as KR_PROMPT
        has_forward = any(any(row.get('metric') == 'FORWARD_PE'
                              for row in c.get('valuation_context', {}).get('metric_states', []))
                          for c in contexts.values())
        return KR_PROMPT + ('\n' + PROMPT if has_forward else '') + extra
    return PROMPT + extra
