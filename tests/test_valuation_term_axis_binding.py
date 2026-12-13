"""Compound valuation aliases are mentions, not new reference authority."""

import pytest

from app.services.kr_forward_valuation_context import calibration_context as kr_context
from app.services.provider_valuation_calibration_context import (
    calibration_context, validate_calibration_output, valuation_mentions,
)
from tests.test_kr_forward_valuation_integration import view as kr_view
from tests.test_r9_rev29_valuation_integration import build_valuation


@pytest.fixture(scope="module")
def us_context(tmp_path_factory):
    return calibration_context(build_valuation(tmp_path_factory.mktemp("native_valuation"))[0])


def refs_by_metric(context):
    return {r["metric"]: r["fact_ref"] for r in context["metric_states"]}


def output(text, refs=(), *, overall="Business conditions only."):
    return dict(overall=dict(overall_reason=overall),
                holder_axis=dict(holder_reason=text, holder_valuation_refs=list(refs)),
                new_buyer_axis=dict(new_buyer_reason="Business conditions only.", new_buyer_valuation_refs=[]))


FORWARD_ALIASES = (
    "\uC120\uD589 PER", "\uC120\uD589 P/E", "Forward PER", "Forward P/E", "fPER(FY1)", "fPER ( FY1 )",
)


@pytest.mark.parametrize("phrase", FORWARD_ALIASES)
def test_us_forward_alias_has_no_embedded_trailing_mention(us_context, phrase):
    refs = refs_by_metric(us_context)
    assert {metric for metric, _ in valuation_mentions(phrase)} <= {"FORWARD_PE", "fPER"}
    assert validate_calibration_output(output(phrase, [refs["FORWARD_PE"]]), us_context)["status"] == "PASS"
    for invalid in ([], [refs["PER"]], [refs["PBR"]]):
        with pytest.raises(ValueError, match="^valuation_reason_requires_axis_ref$"):
            validate_calibration_output(output(phrase, invalid), us_context)


@pytest.mark.parametrize("phrase", ("PER and Forward PER", "Forward P/E, PER", "fPER(FY1) / P/E", "PER / \uC120\uD589 PER"))
def test_separate_trailing_and_forward_mentions_require_both_refs(us_context, phrase):
    refs = refs_by_metric(us_context)
    for wrong in ("PER", "FORWARD_PE"):
        with pytest.raises(ValueError, match="^valuation_reason_requires_axis_ref$"):
            validate_calibration_output(output(phrase, [refs[wrong]]), us_context)
    receipt = validate_calibration_output(output(phrase, [refs["PER"], refs["FORWARD_PE"]]), us_context)
    assert receipt["selected_refs"] == {"holder": [refs["PER"], refs["FORWARD_PE"]], "new_buyer": []}


@pytest.mark.parametrize("phrase", FORWARD_ALIASES)
def test_overall_is_still_prohibited_with_any_spelling(us_context, phrase):
    with pytest.raises(ValueError, match="^valuation_overall_reason_scope$"):
        validate_calibration_output(output("Unchanged.", overall=phrase), us_context)
    with pytest.raises(ValueError, match="^kr_valuation_overall_reason_scope$"):
        validate_calibration_output(output("Unchanged.", overall=phrase), kr_context(kr_view()))


def test_other_ticker_and_other_axis_cannot_bind_forward(us_context):
    refs = refs_by_metric(us_context)
    with pytest.raises(ValueError, match="^valuation_axis_ref_not_owned$"):
        validate_calibration_output(output("Forward PER", ["current-valuation:NYSE:OTHER:FORWARD_PE"]), us_context)
    raw = output("Forward PER")
    raw["new_buyer_axis"]["new_buyer_valuation_refs"] = [refs["FORWARD_PE"]]
    with pytest.raises(ValueError, match="^valuation_reason_requires_axis_ref$"):
        validate_calibration_output(raw, us_context)


@pytest.mark.parametrize("phrase", FORWARD_ALIASES)
def test_kr_requires_exact_explicit_current_or_research_basis(phrase):
    context = kr_context(kr_view())
    refs = refs_by_metric(context)
    current, research = refs["CURRENT_FY1_FPER"], refs["RESEARCH_FY1_PER"]
    current_reason = "\uD604\uC7AC\uAC00 \uAE30\uC900 " + phrase
    research_reason = "KIS \uB9AC\uC11C\uCE58 " + phrase
    for text, yes, no in ((current_reason, current, research), (research_reason, research, current)):
        assert validate_calibration_output(output(text, [yes]), context)["status"] == "PASS"
        with pytest.raises(ValueError, match="^kr_valuation_reason_requires_axis_ref$"):
            validate_calibration_output(output(text, [no]), context)
    both = current_reason + " / " + research_reason
    for no in ([current], [research], []):
        with pytest.raises(ValueError, match="^kr_valuation_reason_requires_axis_ref$"):
            validate_calibration_output(output(both, no), context)
    assert validate_calibration_output(output(both, [current, research]), context)["status"] == "PASS"


def test_unavailable_and_unqualified_refs_are_not_promoted(tmp_path):
    context = calibration_context(build_valuation(tmp_path, forward_value=0)[0])
    refs = refs_by_metric(context)
    assert refs["FORWARD_PE"] is None
    assert validate_calibration_output(output("Forward PER not available"), context)["status"] == "PASS"
    assert validate_calibration_output(output("PER; Forward PER not available", [refs["PER"]]), context)["status"] == "PASS"
    with pytest.raises(ValueError, match="^valuation_reason_requires_axis_ref$"):
        validate_calibration_output(output("PER; Forward PER not available"), context)
    with pytest.raises(ValueError, match="^valuation_axis_ref_not_owned$"):
        validate_calibration_output(output("Forward PER", [refs["PER"].replace(":PER", ":FORWARD_PE")]), context)
    missing = kr_context(kr_view(missing=True))
    assert validate_calibration_output(output("\uD604\uC7AC\uAC00 \uAE30\uC900 fPER(FY1) unavailable"), missing)["status"] == "PASS"
