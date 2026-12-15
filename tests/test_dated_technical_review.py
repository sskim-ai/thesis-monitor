"""Pure, offline tests of changed boundaries. No approval, provider, model or DB."""

import json
from copy import deepcopy

import pytest

from app.services import technical_observations as obs
from app.services import technical_paths as paths
from app.services.completed_observation_change import changed_observation
from app.services.technical_review_display import detail_row, quote_row
from app.services.investor_report_brief import _opening_actions
from app.services.integrated_decision_guidance import prompt_guidance
from app.services.model_input_projection import project_context, projection_receipt
from app.services.new_buyer_v2_contract import technical_refs
from app.services.unified_snapshot_contract import digest

U = obs.UP
V = "BB_50_2.25_UPPER"
W = "BB_60_1.541_UPPER"
E = obs.ENV


def bar(n, c, low=None, high=None, u=100, v=101, env=96, m=0):
    return dict(
        day=f"2026-01-{n:02}",
        close=c,
        open=c,
        low=c - 1 if low is None else low,
        high=c + 1 if high is None else high,
        MACD=m,
        MACD_HIST=m / 2,
        MACD_SIGNAL=m / 2,
        RSI14=50 + m,
        VOLUME_RATIO_20=1,
        **{U: u, V: v, E: env, obs.MID: 86 - n},
    )


def test_repeated_touch_waits_for_departure_and_knowing_the_zone():
    bars = [
        bar(1, 99),
        bar(2, 104),
        bar(3, 100),
        bar(4, 105),
        bar(5, 100),
        bar(6, 102, 100),
        bar(7, 103, 100),
        bar(8, 105),
        bar(9, 103, 100),
        bar(10, 96),
        bar(11, 98, 97, 101),
    ]
    zone = dict(
        low=99,
        high=101,
        known=bars[3]["day"],
        anchors=["daily:2026-01-01:low", "daily:2026-01-03:low"] * 2,
    )
    data = obs.reaction_history(bars, zone)
    assert data["retrospective_visits"] == 2
    assert data["from_above"] == dict(count=2, last=["2026-01-09"] * 2)
    assert data["from_below"]["count"] == 1
    assert data["touched_bars"] == 5 and data["last_contact"] == "2026-01-11"


def test_native_source_alignment_and_defective_candles_are_local():
    row = dict(
        date="2026-01-05",
        open=91,
        high=92,
        low=90,
        close=91,
        bar_state="COMPLETE",
        indicators={U: 98, V: 99, E: float("nan")},
    )
    p = dict(rows=[row], completed_as_of=row["date"])
    assert obs.records(p, {U, E})[0].get(U) == 98
    assert not set(obs.records(p, {U, E})[0]) & {E, V}
    assert obs.records(dict(p, rows=[row, row]), {U}) == []
    for defect in (dict(bar_state="PARTIAL"), dict(open=98), dict(low=None)):
        assert obs.records(dict(p, rows=[dict(row, **defect)]), {U}) == [None]


def test_expansion_is_not_mid_slope_and_price_can_fall_at_cross():
    v = obs.band_path([bar(1, 99, u=95, env=97), bar(2, 98, u=98, env=97)], {U, obs.MID, E})
    assert v["bb36"] == dict(upper_delta=3, mid_delta=-1, half_width_delta=4, price_delta=-1)
    assert v["last_upper_env_cross"]["direction"] == "up"
    assert not v["last_upper_env_cross"]["above_upper"]


def test_failure_reclaim_retest_and_dispersal_same_episode():
    bars = [
        bar(1, 95),
        bar(2, 104),
        bar(3, 97),
        bar(4, 103),
        bar(5, 101, 99),
        bar(6, 104, 103),
        bar(7, 105, 102, v=108),
    ]
    (ep,) = obs.band_path(bars, {U, V})["clusters"]
    assert ep["first_break"]["kind"] == "crossed_up"
    assert ep["earlier_events_omitted"] == 1
    assert [e["kind"] for e in ep["events"]] == ["failed", "reclaimed", "retested", "inside_again"]
    assert ep["latest_cross"]["day"] == bars[3]["day"]
    assert ep["current"]["initial"] == "above" and ep["current"]["dynamic"] == "inside"
    assert not ep["compact"]


def test_missing_or_replaced_bands_do_not_inherit_the_previous_event():
    start = [bar(1, 90), bar(2, 105)]
    missing = bar(3, 104)
    missing.pop(V)
    result = obs.band_path([*start, missing, bar(4, 105)], {U, V})
    assert result["last_closed"][0]["reason"] == "missing"
    assert not result["clusters"][0]["events"]
    swapped = dict(bar(3, 104, u=105, v=112), **{W: 106})
    result = obs.band_path([*start, swapped], {U, V, W})
    assert result["last_closed"][0]["reason"] == "replaced"
    assert not result["clusters"][0]["events"]


def test_falling_bands_are_not_an_actual_price_advance():
    v = obs.band_path([bar(1, 99), bar(2, 98, u=95, v=96)], {U, V})
    cross = v["clusters"][0]["latest_cross"]
    assert cross["price_rose"] is False and not cross["cleared_prior_upper"]


def test_early_turn_is_independent_of_hold_and_latest_evidence():
    rows = [bar(1, 90, 83, m=-2), bar(2, 91, 87, m=-1)]
    w = obs.envelope_path(rows)["wave"]
    assert "early" in w and "hold" not in w and "reclaim" not in w
    out = obs.envelope_path(rows + [bar(3, 89, 87, m=-2)])
    assert out["wave"]["early"]["day"] == rows[1]["day"] and out["wave"]["hold"] == "2026-01-03"
    assert out["latest"]["delta"]["MACD"] < 0 and out["latest"]["delta"]["close"] < 0
    hold = obs.envelope_path([bar(1, 90, 82), bar(2, 89), bar(3, 88)])["wave"]
    assert "hold" in hold and "early" not in hold


def test_failed_wave_can_form_a_new_early_reversal_without_env_reclaim():
    rows = [bar(1, 90, 85), bar(2, 93, m=1), bar(3, 100), bar(4, 94, 86), bar(5, 95, 89, m=2)]
    state = obs.envelope_path(rows)
    assert state["last_failure"]["env_relapse"]
    assert state["wave"]["low"] == 86 and state["wave"]["early"]["day"] == "2026-01-05"
    assert "reclaim" not in state["wave"]
    rows[3][E] = None
    assert obs.envelope_path(rows)["last_failure"] is None


def test_intrabar_undercut_is_not_a_close_breach():
    v = obs.envelope_path([bar(1, 91, 85), bar(2, 93, m=1), bar(3, 90, 84)])
    assert v["last_failure"]["undercut"] and not v["last_failure"]["close_lost"]
    assert v["wave"]["low"] == 84


def test_reclaim_only_knows_confirmed_lows():
    bars = [bar(1, 89, 80), bar(2, 92), bar(3, 100, 90), bar(4, 102)]
    pivots = [
        dict(kind="low", day=b["day"], price=b["low"], confirmed=bars[i + 1]["day"])
        for i, b in enumerate(bars)
        if i in (0, 2)
    ]
    x = obs.low_context(bars, pivots, bars[2]["day"])
    assert x["known_at_event"]["low"] == 80 and x["latest"]["low"] == 90


def case():
    frames = {
        "daily": dict(
            lows={
                "latest": dict(
                    low=98, day="2026-01-01", known="2026-01-02", close_lost=None, undercut=None
                )
            },
            atr={"value": 1},
            bands={"clusters": []},
            ref="chart:d",
        ),
        "weekly": dict(atr={"value": 12}),
    }
    levels = [
        dict(low=99, high=102, kind="unresolved", frame="daily"),
        dict(low=103, high=104, kind="resistance", frame="daily", reactions={}),
        dict(
            low=107,
            high=107,
            kind="dynamic",
            frame="weekly",
            known="2026-01-05",
            line=U,
            ref="line",
        ),
        dict(low=115, high=118, kind="resistance", frame="weekly", reactions={}),
    ]
    candidate = dict(
        low=96,
        high=98,
        support_basis=dict(timeframe="weekly"),
        scenario=dict(reference_price=100, current_target=103, invalidation=94, band_target=103),
    )
    return frames, levels, candidate


@pytest.mark.parametrize("atr,expected", [(12, 0.5), (0, None), (None, None)])
def test_local_stop_conditional_rr_and_lost_line(atr, expected):
    frames, levels, candidate = case()
    frames["weekly"]["atr"]["value"] = atr
    original = deepcopy(candidate)
    x = paths.routes(candidate, frames, levels)
    assert x["current"]["risk_atr"] == expected
    assert x["current"]["recent_low_atr"] == 2
    assert x["current"]["alternatives"] == [
        dict(goal=3, via=[0, 1, 2], at_target=[3], conditional_rr=2.5)
    ]
    assert x["band_mid"]["entry"] == 97 and x["band_mid"]["lost"][0]["price"] == 98
    assert "alternatives" not in x["band_mid"] and original == candidate


def test_overlap_remains_unqualified_and_monthly_stop_not_created():
    frames, levels, candidate = case()
    levels[0]["high"] = 103.5
    candidate["scenario"].update(current_overlap=True, invalidation=None)
    candidate["support_basis"]["timeframe"] = "monthly"
    result = paths.routes(candidate, frames, levels)
    assert result["current"]["at_target"] == [0, 1]
    assert result["current"]["risk_atr"] is None
    assert "conditional_rr" not in result["current"]["alternatives"][0]
    assert "current_rr" not in candidate["scenario"]


def test_distinct_routes_survive_the_real_compact_projection():
    frames, levels, candidate = case()
    other = deepcopy(candidate)
    other["scenario"]["invalidation"] = 90
    review = dict(
        levels=levels,
        frames=frames,
        paths={
            key: paths.routes(c, frames, levels) for key, c in [("one", candidate), ("two", other)]
        },
    )
    original = deepcopy(review)
    wire, _ = project_context("B2", dict(technical_review=review))
    assert review == original
    compact = wire["technical_review"]
    a, b = [compact["paths"][k]["current"]["alternatives"][0] for k in ("one", "two")]
    assert a[:2] == b[:2] and a[2] == 2.5 and b[2] == 1.5
    assert compact["routes"][a[1]]["via"] == [0, 1, 2]
    assert compact["levels"][a[0]][2] == 115
    assert technical_refs({"technical_review": review}) == []
    assert "technical_review.paths" in prompt_guidance()


@pytest.mark.parametrize("storage", ["sorted_json", "reverse", "rotate"])
def test_b2_route_ids_follow_candidate_order_across_storage(storage):
    frames, levels, _ = case()
    review = dict(frames=frames, levels=levels, paths={
        "z": dict(current=dict(via=[0], at_target=[1]),
                  band_mid=dict(via=[1], at_target=[2], alternatives=[
                      dict(via=[1, 2], at_target=[3], goal=3, conditional_rr=2.5)])),
        "a": dict(current=dict(via=[0, 1], at_target=[2])),
        "m": dict(current=dict(via=[1], at_target=[2])),
    })
    context = dict(technical_review=review, entry_structure_comparison=dict(
        candidates=[dict(candidate_id=k) for k in ("z", "no_path", "a", "m")]))

    def project(source):
        wire, _ = project_context("B2", source)
        payload = dict(prompt="B2", input=wire, response_schema={})
        receipt = projection_receipt("B2", ["subject"], source, payload, validation_schema={})
        return wire, digest(payload), receipt

    expected = project(context)
    paths = expected[0]["technical_review"]["paths"]
    assert set(paths) == {"z", "a", "m"}
    assert paths["z"]["current"]["route"] == 0
    assert paths["z"]["band_mid"]["route"] == paths["m"]["current"]["route"] == 1
    assert paths["z"]["band_mid"]["alternatives"] == [[3, 2, 2.5]]
    assert paths["a"]["current"]["route"] == 3
    saved = json.loads(json.dumps(context, sort_keys=storage == "sorted_json"))
    if storage != "sorted_json":
        items = list(saved["technical_review"]["paths"].items())
        saved["technical_review"]["paths"] = dict(
            reversed(items) if storage == "reverse" else items[1:] + items[:1])
    assert saved == context
    assert project(saved) == expected
    assert saved == context


def test_no_goal_beyond_invalidated_setup():
    frames, levels, candidate = case()
    candidate["scenario"]["status"] = "hard_invalid"
    assert all(
        "alternatives" not in paths.routes(candidate, frames, levels)[key]
        for key in ("current", "band_mid")
    )


def test_rendered_prices_stay_separate_and_old_inputs_are_untouched():
    frames, levels, candidate = case()
    session = "2026-01-14"
    review = dict(
        version="review",
        scope="OBSERVATION_ONLY",
        as_of=session,
        source_hash="c" * 64,
        pool_hash="d" * 64,
        currency="USD",
        frames=frames,
        levels=levels,
        paths={"selected": paths.routes(candidate, frames, levels)},
    )
    sc = dict(
        candidate["scenario"],
        as_of=session,
        candidate_id="selected",
        evidence_ref="support",
        current_rr=0.5,
    )
    diag = dict(
        quote_state="QUALIFIED_COMPLETED_CLOSE",
        chart_relationship="DIFFERENT_NUMERIC_PRICE_NOT_ALIGNED",
        combined_price_authority=False,
        quote_value=101,
        denominator_ref="owned",
    )
    context = dict(
        technical_review=review,
        native_technical_context=dict(source_hash="c" * 64),
        valuation_method_catalog=dict(
            subject=dict(completed_session=session, currency="USD"),
            economic_review_diagnostics=dict(quote_diagnostics=[diag]),
        ),
        entry_structure_comparison=dict(
            reference_price=dict(currency="USD", value=100, as_of=session, ref_id="close")
        ),
    )
    row = detail_row(context, session, sc)
    assert digest(review) in row.source_hashes
    assert all(k in row.text for k in ("$98.00", "$94.00", "0.50 ATR", "2.50배", "조건부 중기"))
    assert "$101.00" in quote_row(context, session).text
    assert quote_row(context, "2026-01-13") is None and detail_row({}, session) is None
    diag["quote_state"] = "CONFLICT"
    assert quote_row(context, session) is None
    frames["daily"]["lows"]["latest"].update(low=101, close_lost=session)
    text = detail_row(context, session, sc).text
    assert "단기 회복 약화" in text and "공식 참고선 위" in text and "별개로 재평가" in text
    with pytest.raises(ValueError, match="entry_mismatch"):
        detail_row(context, session, dict(sc, invalidation=92))


def test_opening_keeps_the_fourth_condition_without_guessing_a_price():
    stocks = [
        dict(
            ticker=str(i),
            name="종목" + str(i),
            axes=dict(new_buyer="ATTRACTIVE", holder="HOLD"),
            opening_assessment=dict(action="개장 후 대조", base_is_current=True),
            prices=dict(
                chart_available=True,
                currency="USD",
                invalidation={"value": 85, "timeframe": "daily"},
            ),
        )
        for i in range(4)
    ]
    brief = _opening_actions(dict(stocks=stocks, opening_capture_present=True))
    assert "0/4" in brief and "종목3" in brief and brief.count("개장 후 대조") == 1
    assert "무효화 선택" not in brief


def test_revised_completed_rows_are_observations_only():
    def source(day, close, vol):
        period = dict(
            status="AVAILABLE",
            completed_as_of=day,
            rows=[
                dict(
                    date="2026-01-02",
                    close=close,
                    volume=vol,
                    bar_state="COMPLETE",
                    indicators={U: 100},
                )
            ],
            source_hash="a" * 64,
            indicator_quality={U: "PROVIDER_NATIVE"},
        )
        view = dict(
            provider="native",
            provider_code="SYM",
            market="us",
            cutoff=day,
            indicator_schema="v1",
            allowed_use="MONITORING_TECHNICAL",
            adjusted=True,
            periods=dict(daily=period),
        )
        stock = dict(
            ticker="SYM",
            chart_context=dict(available=True),
            technical_context=dict(
                native_view=view, quality={"D": dict(usable_for_current_reasoning=True)}
            ),
        )
        return dict(
            source_generation_id="gen",
            stocks=dict(
                SYM=dict(
                    fresh_run_id="gen",
                    ticker="SYM",
                    preopen_source=dict(security=dict(canonical_security_id="sec")),
                    packet=dict(stocks=[stock]),
                )
            ),
        )

    old, new = source("2026-01-02", 101, 9), source("2026-01-05", 99, 11)
    row = dict(ticker="SYM", security_id="sec")
    d = changed_observation(old, new, row, "2026-01-02", "2026-01-05", "us")
    assert d["prior_close"] == 101 and d["later_close"] == 99 and d["changes"]
    assert (
        changed_observation(
            old, new, dict(row, security_id="another"), "2026-01-02", "2026-01-05", "us"
        )
        is None
    )


def test_lower_low_before_any_turn_is_not_a_failed_recovery():
    s = obs.envelope_path([bar(1, 90, 85), bar(2, 89, 84), bar(3, 86, 83)])
    assert s["last_failure"] is None and s["wave"]["low"] == 83


def test_cached_comparison_reuses_only_the_same_subject_and_candidate():
    frames, levels, c = case()
    day = "2026-01-09"
    review = dict(
        scope="OBSERVATION_ONLY",
        currency="USD",
        source_hash="n",
        as_of=day,
        paths={"a": paths.routes(c, frames, levels)},
    )
    subject = dict(
        native_technical_context={"source_hash": "n"},
        entry_structure_comparison=dict(
            reference_price=dict(currency="USD", value=100, as_of=day),
            candidates=[dict(c, candidate_id="a")],
        ),
    )
    paths.verify_subject(review, subject)
    for change in (dict(source_hash="x"), dict(currency="KRW"), dict(as_of="2026-01-08")):
        with pytest.raises(ValueError, match="source_mismatch"):
            paths.verify_subject(dict(review, **change), subject)
    review["paths"]["a"]["band_mid"]["entry"] = 95
    with pytest.raises(ValueError, match="entry_mismatch"):
        paths.verify_subject(review, subject)


def test_retained_levels_require_the_accepted_date_and_no_failed_chart_reference():
    day = "2026-01-12"
    stock = dict(
        ticker="SY",
        name="SY",
        status="COMPLETE",
        axes=dict(new_buyer="WAIT", holder="REVIEW"),
        opening_assessment=dict(action="개장 후 대조", base_is_current=True, base_session=day),
        decision_basis_session=day,
        prices=dict(
            price_basis="adjusted_close",
            reference_date=day,
            currency="USD",
            current=100,
            chart_available=False,
            support=dict(label="$90–$92", low=90, high=92),
            invalidation=dict(value=86, timeframe="weekly"),
        ),
    )
    doc = dict(stocks=[stock], market="us", completed=day, opening_capture_present=True)
    text = _opening_actions(doc)
    assert "보존 정규 " + day in text and "$86.00" in text and "0/1" in text
    assert "$86.00" not in _opening_actions(dict(doc, completed="2026-01-13"))
    stock["prices"]["chart_reference"] = dict(state="FAILED")
    assert "$86.00" not in _opening_actions(doc)
