"""New spellings use existing valuation axes without granting eligibility."""

import pytest

from app.services import provider_native_valuation_snapshot as native
from app.services.provider_valuation_calibration_context import (
    calibration_context, validate_calibration_output, valuation_mentions,
)
from tests.test_valuation_term_axis_binding import (
    build_valuation, kr_context, kr_view, output, refs_by_metric, us_context,
)


ALIASES = (
    ("FY1 PER", "fPER"),
    ("FY1 P/E", "fPER"),
    ("\uC120\uD589PER", "FORWARD_PE"),
    ("\uC120\uD589P/E", "FORWARD_PE"),
    ("\uC120\uD589 \uC8FC\uAC00\uC218\uC775\uBE44\uC728", "FORWARD_PE"),
)
CURRENT = "\uD604\uC7AC\uAC00 \uAE30\uC900 FY1 PER"
RESEARCH = "KIS \uB9AC\uC11C\uCE58 FY1 PER"


@pytest.mark.parametrize(("text", "term"), ALIASES)
def test_compound_alias_is_not_also_trailing(us_context, text, term):
    refs = refs_by_metric(us_context)
    assert valuation_mentions(text) == {(term, None)}
    assert validate_calibration_output(output(text, [refs["FORWARD_PE"]]), us_context)["status"] == "PASS"
    for invalid in ([], [refs["PER"]]):
        with pytest.raises(ValueError, match="^valuation_reason_requires_axis_ref$"):
            validate_calibration_output(output(text, invalid), us_context)


@pytest.mark.parametrize("text", ("PER / FY1 P/E", "\uC120\uD589PER / P/E"))
def test_separate_trailing_mention_still_requires_both(us_context, text):
    refs = refs_by_metric(us_context)
    for one in ("PER", "FORWARD_PE"):
        with pytest.raises(ValueError, match="^valuation_reason_requires_axis_ref$"):
            validate_calibration_output(output(text, [refs[one]]), us_context)
    both = [refs["PER"], refs["FORWARD_PE"]]
    assert validate_calibration_output(output(text, both), us_context)["selected_refs"]["holder"] == both


@pytest.mark.parametrize(("text", "basis"), ((CURRENT, "CURRENT_FY1_FPER"), (RESEARCH, "RESEARCH_FY1_PER")))
def test_kr_compound_uses_its_exact_basis(text, basis):
    context = kr_context(kr_view())
    refs = refs_by_metric(context)
    assert valuation_mentions(text) == {("fPER", basis)}
    assert validate_calibration_output(output(text, [refs[basis]]), context)["status"] == "PASS"
    for wrong in ([], [refs[k] for k in ("CURRENT_FY1_FPER", "RESEARCH_FY1_PER") if k != basis]):
        with pytest.raises(ValueError, match="^kr_valuation_reason_requires_axis_ref$"):
            validate_calibration_output(output(text, wrong), context)


def test_kr_both_fy1_bases_still_require_both_refs():
    context = kr_context(kr_view())
    refs = refs_by_metric(context)
    both = [refs["CURRENT_FY1_FPER"], refs["RESEARCH_FY1_PER"]]
    reason = CURRENT + " / " + RESEARCH
    for ref in both:
        with pytest.raises(ValueError, match="^kr_valuation_reason_requires_axis_ref$"):
            validate_calibration_output(output(reason, [ref]), context)
    assert validate_calibration_output(output(reason, both), context)["status"] == "PASS"


def test_overall_scope_remains_separate(us_context):
    with pytest.raises(ValueError, match="^valuation_overall_reason_scope$"):
        validate_calibration_output(output("Business only.", overall="FY1 P/E"), us_context)
    with pytest.raises(ValueError, match="^kr_valuation_overall_reason_scope$"):
        validate_calibration_output(output("Business only.", overall=RESEARCH), kr_context(kr_view()))


def test_alias_does_not_grant_an_unavailable_forward_multiple(tmp_path):
    context = calibration_context(build_valuation(tmp_path, forward_value=0)[0])
    refs = refs_by_metric(context)
    assert refs["FORWARD_PE"] is None
    assert validate_calibration_output(output("FY1 PER unavailable"), context)["status"] == "PASS"
    with pytest.raises(ValueError, match="^valuation_axis_ref_not_owned$"):
        validate_calibration_output(
            output("FY1 PER", [refs["PER"].replace(":PER", ":FORWARD_PE")]), context,
        )


def test_fy1_wording_does_not_set_an_unproven_finnhub_horizon(tmp_path, monkeypatch):
    monkeypatch.setattr(native, "FINNHUB_FORWARD_FY1_PRODUCT_POLICY", None)
    context = calibration_context(build_valuation(tmp_path)[0])
    forward = next(row for row in context["metric_states"] if row["metric"] == "FORWARD_PE")
    assert forward["canonical_horizon"] is None
    assert forward["fact_ref"] is not None
    assert validate_calibration_output(output("FY1 P/E horizon unspecified"), context)["selected_refs"]["holder"] == []
    with pytest.raises(ValueError, match="^valuation_reason_requires_axis_ref$"):
        validate_calibration_output(output("Forward P/E"), context)
    assert forward["canonical_horizon"] is None
