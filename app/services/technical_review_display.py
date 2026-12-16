"""Source-bound explanatory rows, separate from the model's qualitative reason."""

from app.services.detailed_stock_message_service import _row, reference_price_display
from app.services.rr_display import precise_rr_display
from app.services.unified_snapshot_contract import digest

FRAME = {"daily": "일봉", "weekly": "주봉", "monthly": "월봉"}
KIND = {
    "past_high": "과거 고점",
    "box_top": "박스 상단",
    "extension": "확장 가정",
    "dynamic": "동적 밴드",
    "resistance": "수평 저항",
    "support": "지지권",
    "unresolved": "역할 미확정 구간",
}


def _name(level):
    return FRAME[level["frame"]] + " " + KIND[level["kind"]]


def _observations(daily, price, *, comparative=False, wave_history=False):
    lines = []
    bands = daily["bands"]
    trend = bands.get("bb36")
    if trend and trend["upper_delta"] > 0 and trend["mid_delta"] <= 0:
        lines.append(
            "일봉 볼린저 36 상단 상승은 폭 확대에서 왔습니다. 중심선은 "
            + ("하락했습니다." if trend["mid_delta"] < 0 else "보합입니다.")
        )
    elif comparative and trend and "half_width_delta" in trend:
        mid, width, upper = trend["mid_delta"], trend["half_width_delta"], trend["upper_delta"]
        if mid > 0 and width < 0:
            result = "상승" if upper > 0 else "하락"
            lines.append(f"일봉 볼린저 36 중심선 상승과 폭 축소가 겹쳐 상단은 {result}했습니다." if upper
                         else "일봉 볼린저 36 중심선 상승을 폭 축소가 상쇄해 상단은 보합입니다.")
        elif mid < 0 and width > 0:
            lines.append("일봉 볼린저 36 중심선이 하락해 폭 확대에도 상단이 하락했습니다." if upper < 0
                         else "일봉 볼린저 36 중심선 하락을 폭 확대가 상쇄해 상단은 보합입니다.")
        elif mid > 0 and width > 0:
            lines.append("일봉 볼린저 36 중심선 상승과 폭 확대가 함께 상단을 끌어올렸습니다.")
    cross = bands.get("last_upper_env_cross")
    if cross:
        lines.append(
            "최근 선 교차 "
            + cross["day"]
            + " 볼린저 36 상단이 엔벨롭 하단을 "
            + ("상향" if cross["direction"] == "up" else "하향")
            + " 교차했습니다. "
            + (
                "그날 종가는 두 선 위였습니다."
                if cross["above_upper"] and cross["above_env"]
                else "그날 종가는 두 선을 모두 넘지 못했습니다."
            )
        )
    active = [ep for ep in bands["clusters"] if ep.get("latest_cross")]
    if active:
        names = {"above": "위", "below": "아래", "inside": "안"}
        ep = max(active, key=lambda e: e["latest_cross"]["day"])
        event = ep["latest_cross"]
        line = (
            event["day"]
            + " 일봉 밀집선 상단 "
            + ("재통과" if event["kind"] == "reclaimed" else "통과")
            + (
                " · 당시 가격 상승 동반"
                if event["price_rose"]
                else " · 당시 가격 상승 없이 선이 하락"
            )
            + " · 현재 종가는 당시 범위 "
            + names[ep["current"]["at_cross"]]
            + ", 현재 밴드 "
            + names[ep["current"]["dynamic"]]
        )
        if not ep["compact"]:
            line += " · 밴드 간격 확대"
        if any(e["current"]["dynamic"] != ep["current"]["dynamic"] for e in active):
            line += " · 다른 밴드 묶음과 위치 상충"
        lines.append(line)
    env = daily.get("env") or {}
    wave = env.get("wave") or {}
    failure = env.get("last_failure") or {}
    show_prior = (wave_history and failure.get("low") and failure.get("low_day") and failure.get("day")
                  and (failure.get("early") or failure.get("reclaim")))
    if show_prior:
        history = ["이전 파동 저점 " + price(failure["low"]) + "(" + failure["low_day"] + ")"]
        for field, label in (("early", "초기 회복 시도"), ("reclaim", "하단 회복")):
            stamp = failure.get(field)
            if isinstance(stamp, dict):
                stamp = stamp.get("day")
            if stamp:
                history.append(label + " " + stamp)
        reason = ("저점 종가 이탈" if failure.get("close_lost") else
                  "저점 장중 하회" if failure.get("undercut") else
                  "하단 재이탈" if failure.get("env_relapse") else "파동 종료")
        history.append(failure["day"] + " " + reason + " · 새 파동과 분리해 평가")
        lines.append(" → ".join(history))
    if wave.get("early") or wave.get("reclaim") or wave.get("hold"):
        state = []
        if env.get("last_failure") and not show_prior:
            state.append("이전 파동 종료 " + env["last_failure"]["day"])
        state.append(
            "엔벨롭 하단 접촉 파동 저점 " + price(wave["low"]) + "(" + wave["low_day"] + ")"
        )
        if wave.get("early"):
            state.append("하단 아래 반전 시도 " + wave["early"]["day"])
        elif wave.get("hold") and not wave.get("reclaim"):
            state.append("후속 두 봉 저점 유지 · 초기 반전 근거 미확인")
        if wave.get("reclaim"):
            delta = wave["reclaim"].get("price_delta")
            state.append(
                "하단 회복 "
                + wave["reclaim"]["day"]
                + ("(종가 상승 미동반)" if delta is not None and delta <= 0 else "")
            )
        latest = env["latest"]
        state.append("현재 하단 " + ("이상" if latest["vs_env"] >= 0 else "아래"))
        if (latest["delta"].get("close") or 0) < 0:
            state.append("최근 종가 하락")
        lines.append(" · ".join(state))
    elif comparative and wave.get("low_day") and wave.get("low"):
        lines.append("엔벨롭 하단 접촉 파동의 잠정 저점 " + price(wave["low"]) + "("
                     + wave["low_day"] + ") · 이 관측만으로 초기 반전 미확인")
    return lines


def _distinct_goals(levels, alternatives):
    """Two non-overlapping observations at most. No payoff ranking."""
    choices = sorted(alternatives, key=lambda a: (
        levels[a["goal"]]["kind"] == "extension", levels[a["goal"]]["low"]))
    if not choices:
        return []
    first = levels[choices[0]["goal"]]
    second = next((a for a in choices[1:] if levels[a["goal"]]["low"] > first["high"]), None)
    return [choices[0], second] if second else choices[:1]


def _route_notes(levels, goal, variant, describe, price, *, wave_history=False):
    """Summarize only this route, keeping entry, first overlap and later barriers apart."""
    first, entry = variant["first"], variant["entry"]
    via = sorted((levels[i] for i in goal["via"] if levels[i]["kind"] != "support"
                  and levels[i]["low"] != first), key=lambda z: (z["low"], -z["high"]))
    notes = []
    crossing = next((z for z in via if z["low"] <= entry < z["high"]), None)
    first_zone = None
    if wave_history:
        crossing = max((z for z in via if z["low"] <= entry < z["high"]),
                       key=lambda z: z["high"], default=None)
        first_zone = max((levels[i] for i in goal["via"] if levels[i]["kind"] == "resistance"
                          and levels[i]["low"] == first < levels[i]["high"]),
                         key=lambda z: z["high"], default=None)
        if first_zone:
            notes.append("첫 저항 구간 상단 " + price(first_zone["high"]))
    if crossing:
        notes.append("출발 구간 상단 " + price(crossing["high"]))
    start = crossing["high"] if crossing else entry
    before = next((z for z in via if start < z["low"] and z["high"] < first), None)
    overlap = next((z for z in via if entry < z["low"] <= first <= z["high"]), None)
    if before:
        notes.append("첫 저항 전 " + describe(before))
    if overlap:
        notes.append("첫 저항과 겹치는 " + describe(overlap))
    # One observed price structure and one independent moving level when available.
    end = first_zone["high"] if wave_history and first_zone else first
    if first_zone:
        # Keep any visible extension, but avoid counting contained levels twice.
        for z in via:
            if z["kind"] == "resistance" and first < z["low"] <= end < z["high"]:
                end = z["high"]
        if end > first_zone["high"]:
            notes.append("겹치는 후속 저항 상단 " + price(end))
    after = [z for z in via if z["low"] > end and
             not any(x and x["low"] <= z["low"] <= x["high"] for x in (crossing, overlap))]
    zone = next((z for z in after if z["kind"] != "dynamic"), None)
    moving = [z for z in after if z["kind"] == "dynamic"
              and not (zone and zone["low"] <= z["low"] <= zone["high"])]
    band = next((z for z in reversed(moving) if z["frame"] == levels[goal["goal"]]["frame"]),
                moving[-1] if moving else None)
    for z in sorted((z for z in (zone, band) if z), key=lambda z: z["low"]):
        notes.append("첫 저항 이후 " + describe(z))
    return notes


def _selected(review, sc, price, *, comparative=False, wave_history=False):
    path = review["paths"].get(sc.get("candidate_id"))
    if not path:
        return []
    cur = path["current"]
    stop = path["official_stop"]
    if (
        cur["entry"] != sc.get("reference_price")
        or cur["first"] != sc.get("current_target")
        or stop != sc.get("invalidation")
        or review["as_of"] != sc.get("as_of")
    ):
        raise ValueError("technical_review_entry_mismatch")
    levels = review["levels"]
    daily = review["frames"]["daily"]
    lines = []
    low = daily["lows"].get("latest")
    risk = []
    if low:
        risk.append(f"최근 일봉 저점 {price(low['low'])}({low['day']}, {low['known']} 확인)")
        if low["close_lost"]:
            risk.append("확인 후 종가 하회 이력 " + low["close_lost"])
            if cur["entry"] < low["low"]:
                risk.append(
                    "현재도 저점 아래로 단기 회복 약화"
                    + (" · 기준가는 공식 참고선 위" if stop and cur["entry"] > stop else "")
                )
            else:
                risk.append("현재 저점 이상 복귀 · 이전 파동 지속 여부 재확인")
        elif low["undercut"]:
            risk.append("장중 하회 이력 " + low["undercut"])
        if cur.get("recent_low_atr") is not None:
            risk.append(f"기준가와 저점 거리 {cur['recent_low_atr']:.2f} 일봉 ATR")
    event = daily["lows"].get("event_low")
    if event and (not low or event["day"] > low["day"]):
        risk.append("회복 관측 봉 저가 " + price(event["low"]) + "(" + event["day"] + ")")
    reclaim = path.get("support_reclaim", {}).get("event_low")
    if reclaim and reclaim.get("day") != (event or {}).get("day"):
        risk.append(
            FRAME[path["risk_frame"]]
            + " 지지 재회복 봉 저가 "
            + price(reclaim["low"])
            + "("
            + reclaim["day"]
            + ")"
        )
    if stop:
        text = FRAME[path["risk_frame"]] + " 공식 무효화 참고선 " + price(stop)
        if cur.get("risk_atr") is not None:
            text += f" · 기준가와 거리 {cur['risk_atr']:.2f} ATR"
            if cur["risk_atr"] < 1:
                text += "(해당 주기 평균 진폭보다 좁음)"
        risk.append(text)
    if wave_history:
        wave = (daily.get("env") or {}).get("wave") or {}
        if stop and wave.get("low") and wave["low"] < stop and wave.get("low_day"):
            risk.append("일봉 파동 저점이 공식 참고선 아래에 있습니다. 장중 저가만으로 "
                        + FRAME[path["risk_frame"]] + " 무효화 확정 여부를 판단할 수 없습니다.")
        if sc.get("current_rr") is None and sc.get("current_rr_reason") == "ACTIVE_RESISTANCE_OVERLAP":
            risk.append("기준가가 저항 구간과 겹쳐 공식 손익비 미산출 · 중기 가정으로 대체할 수 없습니다.")
    if risk:
        lines.append(" / ".join(risk))
    first = cur["first"]
    obstacle = sc.get("possible_current_barrier_basis") or {}
    lo, hi = obstacle.get("zone_low"), obstacle.get("zone_high")
    if lo and hi and first and (lo <= first <= hi or price(lo) == price(first)):
        lines.append(
            "역할 미확정 장벽 "
            + price(lo)
            + "–"
            + price(hi)
            + "과 첫 목표는 "
            + ("겹칩니다." if lo <= first <= hi else "표시 가격이 같습니다.")
            + " 추가 상승 여력으로 중복 계산하지 않습니다."
        )

    def describe(z):
        label = _name(z) + " " + price(z["low"])
        if z["high"] > z["low"]:
            label += "–" + price(z["high"])
        if z["kind"] == "dynamic":
            if comparative and z.get("line") == "ENV_200_20_LOWER":
                label = FRAME[z["frame"]] + " 엔벨롭 하단 " + price(z["low"])
            label += "(" + z["known"] + " 기준, 재확인)"
        if z["kind"] == "extension":
            label += f"({z['ratio']}배)"
        return label

    if first:
        target = next(
            (
                levels[i]
                for i in cur["at_target"]
                if levels[i]["kind"] == "resistance" and levels[i]["low"] == first
            ),
            None,
        )
        if target:
            reactions = target.get("reactions", {})
            reaction = reactions.get("from_below")
            if reaction:
                lines.append(
                    FRAME[target["frame"]]
                    + " 첫 저항 구간 확정 후 아래에서 접근해 밀린 독립 반응 "
                    + f"{reaction['count']}회 · 최근 반응 {reaction['last'][1]} · 최근 접촉 {reactions['last_contact']}"
                )
    for key, label in (("current", "기준가"), ("band_mid", "지지권 중심 가정")):
        variant = path.get(key, {})
        if not variant:
            continue
        if variant.get("lost"):
            top = max(variant["lost"], key=lambda x: x["price"])
            kind = {
                "recent_daily_low": "최근 저점",
                "reclaim_low": "회복 봉 저가",
                "breakout_edge": "돌파 당시 상단",
                "retested_support": "재시험 지지 하단",
            }[top["kind"]]
            lines.append(
                label
                + " "
                + price(variant["entry"])
                + "에서는 "
                + kind
                + " "
                + price(top["price"])
                + " 아래입니다. 기존 파동의 중기 손익비를 이어 쓰지 않고 재회복 후 다시 평가합니다."
            )
            continue
        if comparative:
            goals = _distinct_goals(levels, variant.get("alternatives") or [])
            for n, target in enumerate(goals):
                level = levels[target["goal"]]
                step = label + " " + price(variant["entry"]) + " → 첫 저항 " + price(variant["first"])
                if key == "current" and sc.get("current_rr") is None:
                    step += "(공식 손익비 미산출)"
                if n and goals[0]["goal"] in target["via"]:
                    step = (label + " " + price(variant["entry"]) + " → 앞선 경로와 "
                            + describe(levels[goals[0]["goal"]]) + " 통과 가정")
                    old_ids = set(goals[0]["via"]) | {goals[0]["goal"]}
                    previous = levels[goals[0]["goal"]]
                    target = dict(target, via=[i for i in target["via"] if i not in old_ids
                                               and levels[i]["high"] > previous["high"]])
                for note in _route_notes(levels, target, variant, describe, price, wave_history=wave_history):
                    step += " · " + note
                step += " · 조건부 중기 " + describe(level)
                if level["high"] != level["low"]:
                    step += "(하단 기준)"
                if low and low["close_lost"] and variant["entry"] < low["low"]:
                    step += " · 기존 회복 파동과 별개로 재평가"
                elif "conditional_rr" in target:
                    step += " · 같은 무효화선 가정 " + precise_rr_display(target["conditional_rr"])
                lines.append(step)
            continue
        # Compare the nearest distinct, sourced horizontal/swing goal first.
        # No ranking by payoff. Use a sourced extension only as a labelled alternative.
        alternatives = variant.get("alternatives") or []
        goal = next(
            (a for a in alternatives if levels[a["goal"]]["kind"] != "extension"),
            alternatives[0] if alternatives else None,
        )
        if not goal:
            continue
        goal_level = levels[goal["goal"]]
        step = label + " " + price(variant["entry"]) + " → 첫 저항 " + price(variant["first"])
        if key == "current" and sc.get("current_rr") is None:
            step += "(공식 손익비 미산출)"
        via = [
            levels[i]
            for i in goal["via"]
            if levels[i]["kind"] != "support" and levels[i]["low"] != variant["first"]
        ]
        if via:
            chosen = next((z for z in via if z["kind"] == "unresolved"), via[0])
            if chosen["low"] <= variant["entry"] < chosen["high"]:
                step += " · 출발 구간에서 남은 " + _name(chosen) + " 상단 " + price(chosen["high"])
            elif chosen["low"] <= variant["first"] <= chosen["high"]:
                step += " · 첫 저항과 겹치는 " + describe(chosen)
            else:
                step += (
                    " · 첫 저항 전 " if chosen["high"] < variant["first"] else " · 첫 저항 이후 "
                ) + describe(chosen)
        if low and low["close_lost"] and variant["entry"] < low["low"]:
            step += " · 기존 회복 파동과 별개로 재평가"
        step += " · 조건부 중기 " + describe(goal_level)
        if goal_level["high"] != goal_level["low"]:
            step += "(하단 기준)"
        if "conditional_rr" in goal:
            step += " · 같은 무효화선 가정 " + precise_rr_display(goal["conditional_rr"])
        lines.append(step)
    if any("조건부 중기" in line for line in lines):
        lines.append(
            "중기 비교는 주요 장벽만 표시합니다. 공식 손익비와 구분하며 돌파 확인 후에는 실제 진입가로 다시 계산합니다."
        )
    return lines


def detail_row(context, session, scenario=None, *, comparative=False, wave_history=False):
    review = context.get("technical_review")
    if not review or review["as_of"] != session:
        return None
    if (
        review["scope"] != "OBSERVATION_ONLY"
        or review["source_hash"] != context["native_technical_context"]["source_hash"]
        or review["currency"] not in ("KRW", "USD")
    ):
        raise ValueError("technical_review_source_mismatch")
    daily = review["frames"]["daily"]

    def price(x):
        return reference_price_display(x, review["currency"])

    lines = _observations(daily, price, comparative=comparative, wave_history=wave_history)
    refs = [daily["ref"]]
    if scenario:
        lines.extend(_selected(review, scenario, price, comparative=comparative, wave_history=wave_history))
        refs.append(scenario["evidence_ref"])
    if not lines:
        return None
    binding = digest(review)
    return _row(
        "price",
        "dated-observations",
        "자료 기반 보충 설명 · " + session + " 완료장\n" + "\n".join(lines),
        facts=refs,
        hashes=(binding, review["source_hash"], review["pool_hash"]),
        formatting=review["version"],
    )


def quote_row(context, session):
    """Print only a numeric conflict already qualified by the method owner."""
    if not context.get("technical_review") or not session:
        return None
    catalog = context.get("valuation_method_catalog") or {}
    subject = catalog.get("subject") or {}
    if subject.get("completed_session") != session or subject.get("currency") not in ("KRW", "USD"):
        return None
    prices = {}
    review = catalog.get("economic_review_diagnostics") or {}
    for item in review.get("quote_diagnostics", []):
        if (
            item.get("quote_state") == "QUALIFIED_COMPLETED_CLOSE"
            and item.get("combined_price_authority") is False
            and item.get("chart_relationship") == "DIFFERENT_NUMERIC_PRICE_NOT_ALIGNED"
        ):
            prices.setdefault(item["quote_value"], []).append(item["denominator_ref"])
    if not prices:
        return None
    quote = context["entry_structure_comparison"]["reference_price"]
    if quote["currency"] != subject["currency"] or quote["as_of"] != session:
        return None

    def price(x):
        return reference_price_display(x, quote["currency"])

    text = " · ".join(
        [
            session + " 가치평가 비교 종가 " + ", ".join(map(price, prices)),
            "조정 차트 기준가 " + price(quote["value"]),
            "지지·목표와 손익비는 차트 기준으로만 비교합니다.",
        ]
    )
    return _row(
        "valuation",
        "separate-comparison-price",
        text,
        facts=(quote["ref_id"], *(ref for refs in prices.values() for ref in refs)),
        hashes=(digest(review), digest(quote)),
        formatting="qualified-method-and-chart-prices-v1",
    )
