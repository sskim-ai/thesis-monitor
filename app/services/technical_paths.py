"""Non-authoritative observations for a fresh integrated decision only.

The owner of each candidate still calculates every official price, eligibility
and RR. These comparisons use a common, dated, source-bound observation set.
"""

from app.services.entry_candidate_basis import statement
from app.services.entry_price_basis import frame_matches_price
from app.services.technical_observations import (
    band_path,
    envelope_path,
    finite,
    low_context,
    reaction_history,
    records,
)
from app.services.unified_snapshot_contract import digest


def positive(v):
    return finite(v) and v > 0


def _frame(source, stock, native, tf, quote, fields):
    """Require both the Native projection and compatible chart candle."""
    period = native["periods"].get(tf) or {}
    owned = stock["technical_context"]["native_view"]["periods"].get(tf) or {}
    visible = fields.get("canonical:chart:" + tf)
    frame = stock["chart_context"]["timeframes"].get(tf) or {}
    as_of = period.get("as_of")
    if (
        not visible
        or not as_of
        or visible["as_of"] != as_of
        or period.get("status") != "AVAILABLE"
        or owned.get("status") != "AVAILABLE"
        or owned.get("completed_as_of") != as_of
        or not period.get("source_hash")
        or period["source_hash"] != owned.get("source_hash")
        or not frame_matches_price(
            dict(frame, currency=quote["currency"]),
            timeframe=tf,
            frame_as_of=as_of,
            price=quote,
            session=quote["as_of"],
        )
    ):
        return None
    allowed = {
        k
        for k, ref in period["evidence_refs"].items()
        if ref
        and period["indicator_quality"].get(k) == "PROVIDER_NATIVE"
        and owned["indicator_quality"].get(k) == "PROVIDER_NATIVE"
        and finite(period["indicators"].get(k))
        and period["indicators"][k] == owned["indicators"].get(k)
    }
    rows = records(owned, allowed)
    if not rows or not rows[-1] or not allowed or rows[-1]["close"] != frame["candle"]["close"]:
        return None
    # An invalid candle cannot be silently skipped when tracing an episode.
    start = max((i + 1 for i, r in enumerate(rows) if r is None), default=0)
    rows = rows[start:]
    if any(rows[-1].get(k) != period["indicators"][k] for k in allowed):
        return None
    bands = band_path(rows, allowed)
    env = envelope_path(rows)
    wave = (env or {}).get("wave") or {}
    pivots = source.get("pivots", {}).get(tf, [])
    events = [
        e["latest_cross"]["day"]
        for e in bands["clusters"]
        if e.get("latest_cross", {}).get("price_rose")
    ]
    if wave.get("reclaim"):
        events.append(wave["reclaim"]["day"])
    if wave.get("early"):
        events.append(wave["early"]["day"])
    lows = low_context(rows, pivots, max(events, default=None))
    view = dict(
        as_of=as_of,
        window_start=rows[0]["day"],
        skipped_through_gap=start,
        ref=visible["ref_id"],
        bands=bands,
        env=env,
        lows=lows,
    )
    return view, rows, allowed


def _levels(fields, frames, stock, quote):
    levels = []
    chart = stock["chart_context"]["structure"]
    for ref, row in fields.items():
        label = row.get("label")
        if label not in (
            "chart_major_swing",
            "chart_box",
            "chart_fibonacci",
            "chart_structure_atr",
        ):
            continue
        v = statement(row)
        tf = v.get("timeframe")
        if (
            tf not in frames
            or v.get("currency") != quote["currency"]
            or not row.get("as_of")
            or row["as_of"] > quote["as_of"]
        ):
            continue

        def add(kind, value, **extra):
            if positive(value):
                levels.append(dict(frame=tf, kind=kind, low=value, high=value, ref=ref, **extra))

        if label == "chart_structure_atr":
            atr = chart.get("atr", {}).get(tf, {})
            if (
                atr.get("available")
                and atr.get("method") == "wilder_recursive"
                and atr.get("period") == 14
                and v.get("period") == "Wilder 14"
                and v.get("value") == atr.get("value")
                and row["as_of"] == quote["as_of"]
                and positive(v["value"])
            ):
                frames[tf]["atr"] = dict(value=v["value"], ref=ref)
        elif label == "chart_major_swing" and v.get("kind") == "high":
            if v.get("confirmed_at") and row["as_of"] <= v["confirmed_at"] <= frames[tf]["as_of"]:
                add("past_high", v.get("price"), known=v["confirmed_at"], day=row["as_of"])
        elif label == "chart_box":
            add("box_top", v.get("box_high"), known=row["as_of"])
        elif label == "chart_fibonacci":
            original = chart.get("fibonacci", {}).get(v.get("anchor_type")) or {}
            if (
                original.get("usable_as_context") is True
                and not original.get("audit_only")
                and original.get("extensions") == v.get("extensions")
                and original.get("high_date") == v.get("high_date")
                and original.get("low_date") == v.get("low_date")
            ):
                for ratio, level in v.get("extensions", {}).items():
                    if ratio in ("1.618", "2.618"):
                        add("extension", level, ratio=ratio, anchor_day=row["as_of"])
    return levels


def _distance(p, line, frame):
    atr = (frame.get("atr") or {}).get("value")
    if positive(atr) and positive(line) and p > line:
        return round((p - line) / atr, 4)
    return None


def _route(p, target, levels):
    ids, overlaps = [], []
    if positive(target) and target > p:
        for i, z in enumerate(levels):
            if z["high"] <= p or z["low"] > target or z["kind"] in ("extension", "support"):
                continue
            if z["low"] <= target <= z["high"]:
                overlaps.append(i)
            elif z["low"] < target:
                ids.append(i)
    return dict(via=ids, at_target=overlaps)


def _comparison(p, stop, t, levels, lost, risk, low, daily):
    result = dict(
        entry=p,
        first=t,
        **_route(p, t, levels),
        risk_atr=_distance(p, stop, risk),
        recent_low_atr=_distance(p, low, daily),
    )
    if lost:
        result.update(lost=lost, condition="NEW_SETUP_REASSESS_AFTER_RECLAIM")
        return result
    # Each alternative has its own complete path in the retained level set.
    # A missing first target cannot be replaced by an extension.
    if not (positive(t) and p < t):
        return result
    seen = set()
    alternatives = []
    for i, z in enumerate(levels):
        m = z["low"]
        if (
            m <= t
            or z["kind"] not in ("resistance", "past_high", "box_top", "extension")
            or m in seen
            or any(
                other["low"] <= t <= other["high"] and m <= other["high"]
                for other in levels
                if other["kind"] == "resistance"
            )
        ):
            continue
        seen.add(m)
        item = dict(goal=i, **_route(p, m, levels))
        if positive(stop) and stop < p:
            item["conditional_rr"] = round((m - p) / (p - stop), 6)
        alternatives.append(item)
    if alternatives:
        result["alternatives"] = alternatives
    return result


def routes(candidate, frames, levels):
    sc = candidate.get("scenario") or {}
    p, stop = sc.get("reference_price"), sc.get("invalidation")
    if not positive(p):
        return {}
    tf = (candidate.get("support_basis") or {}).get("timeframe")
    daily = frames.get("daily", {})
    risk = frames.get(tf, {}) if tf in ("daily", "weekly") else {}
    low = daily.get("lows", {}).get("latest", {}).get("low")
    current = _comparison(p, stop, sc.get("current_target"), levels, [], risk, low, daily)
    if sc.get("status") in ("hard_invalid", "accelerated_invalid") or (
        positive(stop) and p <= stop
    ):
        current.pop("alternatives", None)
        current["condition"] = "INVALIDATED_REASSESS"
    result = dict(current=current, risk_frame=tf, official_stop=stop)
    lo, hi = candidate.get("low"), candidate.get("high")
    if not positive(lo) or not positive(hi) or lo > hi:
        return result
    band = (lo + hi) / 2
    lost = []
    if band < p:
        if positive(low) and band < low <= p:
            lost.append(dict(kind="recent_daily_low", price=low))
        for cluster in daily.get("bands", {}).get("clusters", []):
            cross = cluster.get("latest_cross") or {}
            if cluster["active"] and cross.get("price_rose") and band < cross["range"][1] <= p:
                lost.append(dict(kind="breakout_edge", price=cross["range"][1], day=cross["day"]))
        wave = (daily.get("env") or {}).get("wave") or {}
        if wave.get("reclaim") and band < wave["reclaim"]["low"] <= p:
            lost.append(
                dict(kind="reclaim_low", price=wave["reclaim"]["low"], day=wave["reclaim"]["day"])
            )
        for i, z in enumerate(levels):
            if (
                z["kind"] == "support"
                and band < z["low"] <= p
                and z.get("basis", "").startswith("OBSERVED_RETEST:")
            ):
                lost.append(dict(kind="retested_support", price=z["low"], level=i))
    result["band_mid"] = _comparison(
        band, stop, sc.get("band_target"), levels, lost, risk, low, daily
    )
    if current.get("condition") == "INVALIDATED_REASSESS":
        result["band_mid"].pop("alternatives", None)
        result["band_mid"]["condition"] = "INVALIDATED_REASSESS"
    return result


def build_review(source, context, subject):
    """No raw files or new eligibility. Project exactly the current verified subject."""
    native = subject.get("native_technical_context") or {}
    comparison = subject.get("entry_structure_comparison") or {}
    quote = comparison.get("reference_price") or {}
    stock = ((source.get("packet") or {}).get("stocks") or [{}])[0]
    chart = stock.get("chart_context") or {}
    view = (stock.get("technical_context") or {}).get("native_view") or {}
    if (
        not native
        or not chart.get("available")
        or not view.get("source_hash")
        or view.get("allowed_use") != "MONITORING_TECHNICAL"
        or view.get("adjusted") is not True
        or any(
            view.get(k) != native.get(k)
            for k in ("source_hash", "provider_code", "market", "cutoff", "indicator_schema")
        )
        or source.get("ticker") != subject["ticker"]
        or stock.get("ticker") != subject["ticker"]
        or source.get("fresh_run_id") != subject["source_generation_id"]
        or comparison.get("security_id") != subject["security_id"]
        or quote.get("basis") != "adjusted_close"
        or not positive(quote.get("value"))
        or quote.get("as_of") != view.get("cutoff")
    ):
        return None
    extra = source.get("chart_observation_sources") or {}
    if extra and (
        extra.get("native_hash") != native["source_hash"]
        or extra.get("ticker") != source["ticker"]
        or extra.get("session") != quote["as_of"]
        or extra.get("market") != source["market"]
        or any(
            extra["quote"].get(k) != quote.get(k) for k in ("basis", "value", "currency", "as_of")
        )
    ):
        return None
    eligible = {
        r["ref_id"]
        for r in context["source_use_projection"]["source_permissions"]
        if "ENTRY" in r.get("allowed_uses", ())
    }
    fields = {r["ref_id"]: r for r in context["decision_evidence"] if r["ref_id"] in eligible}
    frames, levels, reclaims = {}, [], {}
    for tf in ("daily", "weekly", "monthly"):
        data = _frame(extra, stock, native, tf, quote, fields)
        if not data:
            continue
        frame, bars, allowed = data
        frames[tf] = frame
        for c in comparison.get("candidates", []):
            if c.get("support_basis", {}).get("timeframe") == tf:
                reclaim = (c.get("scenario", {}).get("observed_support_reclaim") or {}).get(
                    "reclaim_date"
                )
                if reclaim:
                    context_lows = low_context(bars, extra.get("pivots", {}).get(tf, []), reclaim)
                    if "event_low" in context_lows:
                        reclaims[c["candidate_id"]] = {
                            k: v for k, v in context_lows.items() if k != "latest"
                        }
        if tf not in extra.get("frames", []):
            continue
        for z in extra["zones"]:
            if z["frame"] != tf or not bars[0]["day"] <= z["known"] <= frame["as_of"]:
                continue
            reaction = reaction_history(bars, z)
            levels.append(
                dict(
                    frame=tf,
                    kind=z["role"],
                    low=z["low"],
                    high=z["high"],
                    ref=frame["ref"],
                    known=z["known"],
                    basis=z["basis"],
                    anchors=z["anchors"],
                    origin=z["source"],
                    anchor_refs=z["refs"],
                    reactions=reaction,
                )
            )
        for name in sorted(allowed):
            if name.endswith(("_UPPER", "_LOWER")) and positive(bars[-1].get(name)):
                value = bars[-1][name]
                levels.append(
                    dict(
                        frame=tf,
                        kind="dynamic",
                        low=value,
                        high=value,
                        ref=native["periods"][tf]["evidence_refs"][name],
                        line=name,
                        known=frame["as_of"],
                    )
                )
    if "daily" not in frames:
        return None
    levels.extend(_levels(fields, frames, stock, quote))
    viable = [
        c
        for c in comparison["candidates"]
        if c.get("price_basis") == quote["basis"]
        and c.get("currency") == quote["currency"]
        and c.get("as_of") == quote["as_of"]
        and (c.get("scenario") or {}).get("reference_price") == quote["value"]
        and c.get("support_basis", {}).get("timeframe") in frames
    ]
    # Keep horizontal evidence near the actual structures and all material
    # barriers in the retained span. No quota or score determines a goal.
    p = quote["value"]
    starts = [p] + [(c["low"] + c["high"]) / 2 for c in viable]
    # A zone containing an entry or below it may be relevant as a lost
    # retest. Omit distant levels only when entirely below every start.
    all_count = len(levels)
    lower = min(starts)
    levels = sorted(
        (z for z in levels if z["high"] >= lower or z["kind"] == "support"),
        key=lambda z: (z["low"], z["high"], z["kind"], z["frame"]),
    )
    return dict(
        version="tm-dated-technical-review-v1",
        scope="OBSERVATION_ONLY",
        as_of=quote["as_of"],
        currency=quote["currency"],
        source_hash=native["source_hash"],
        pool_hash=digest(extra),
        coverage="CONFIRMED_POOL_AND_PROJECTED_FIELDS" if extra else "RETAINED_SUBSET",
        observed_frames=sorted(set(frames).intersection(extra.get("frames", []))),
        omitted_below=all_count - len(levels),
        frames=frames,
        levels=levels,
        paths={
            c["candidate_id"]: dict(
                routes(c, frames, levels),
                **(
                    {"support_reclaim": reclaims[c["candidate_id"]]}
                    if c["candidate_id"] in reclaims
                    else {}
                ),
            )
            for c in viable
        },
    )


def verify_subject(review, subject):
    """A cached observation belongs to the same price and unselected candidates."""
    comparison = subject["entry_structure_comparison"]
    quote = comparison["reference_price"]
    if (
        review.get("scope") != "OBSERVATION_ONLY"
        or not review.get("source_hash")
        or review["source_hash"]
        != (subject.get("native_technical_context") or {}).get("source_hash")
        or review.get("as_of") != quote["as_of"]
        or review.get("currency") != quote["currency"]
    ):
        raise ValueError("technical_review_source_mismatch")
    candidates = {c["candidate_id"]: c for c in comparison["candidates"]}
    for key, path in review["paths"].items():
        candidate = candidates.get(key) or {}
        sc = candidate.get("scenario") or {}
        if (
            not sc
            or path["current"]["entry"] != quote["value"]
            or path["current"]["entry"] != sc.get("reference_price")
            or path["current"]["first"] != sc.get("current_target")
            or path["official_stop"] != sc.get("invalidation")
            or path["risk_frame"] != candidate.get("support_basis", {}).get("timeframe")
            or (
                "band_mid" in path
                and (
                    path["band_mid"]["first"] != sc.get("band_target")
                    or path["band_mid"]["entry"] != (candidate["low"] + candidate["high"]) / 2
                )
            )
        ):
            raise ValueError("technical_review_entry_mismatch")


def compact_review(wire, removed):
    """Share identical price paths, never share option-specific risk or returns."""
    review = wire.get("technical_review")
    if not review:
        return
    routes_by_levels, table = {}, []

    def share(row):
        if not row or "via" not in row:
            return
        key = tuple(row["via"]), tuple(row["at_target"])
        if key not in routes_by_levels:
            routes_by_levels[key] = len(table)
            table.append(dict(via=row["via"], at_target=row["at_target"]))
        row["route"] = routes_by_levels[key]
        del row["via"], row["at_target"]

    # Canonical JSON reorders mapping keys. Allocate shared route IDs in the
    # original candidate order, skipping candidates without an eligible path.
    paths = review["paths"]
    candidates = (wire.get("entry_structure_comparison") or {}).get("candidates")
    ordered = paths.values() if candidates is None else [
        paths[c["candidate_id"]] for c in candidates if c["candidate_id"] in paths
    ]
    for path in ordered:
        for key in ("current", "band_mid"):
            variant = path.get(key, {})
            share(variant)
            for target in variant.get("alternatives", []):
                share(target)
    review["routes"] = table
    review["indexing"] = "ZERO_BASED_LEVELS_AND_ROUTES"
    # Columnar wire representation. All target and route indices still refer
    # to the same ordered list. The full anchor membership stays in the owner.
    review["level_columns"] = ["frame", "kind", "low", "high_or_same", "source"]
    review["horizontal_source_columns"] = [
        "known",
        "basis",
        "origin",
        "anchor_count",
        "latest_anchor",
        "retrospective_visits",
        "touch_bars",
        "last_contact",
        "from_above",
        "from_below",
    ]
    review["reaction_columns"] = ["independent_visits", "last_touch", "last_response"]
    review["alternative_columns"] = ["goal", "route", "conditional_rr"]
    review["dynamic_ref"] = "native_technical_context.periods[frame].evidence_refs[line]"
    review["horizontal_ref"] = "frames[frame].ref"
    for path in ordered:
        for key in ("current", "band_mid"):
            variant = path.get(key, {})
            if "alternatives" in variant:
                variant["alternatives"] = [
                    [a["goal"], a["route"], a.get("conditional_rr")]
                    for a in variant["alternatives"]
                ]

    def reaction(item):
        return [item["count"], *item["last"]] if item else None

    for i, z in enumerate(review["levels"]):
        if "anchors" in z:
            r = z["reactions"]
            source = [
                z["known"],
                z["basis"],
                "v3" if z["origin"] == "price_structure_wave_fibonacci_v3" else z["origin"],
                len(z["anchors"]),
                max(z["anchors"]),
                r["retrospective_visits"],
                r["touched_bars"],
                r["last_contact"],
                reaction(r.get("from_above")),
                reaction(r.get("from_below")),
            ]
            for k in ("anchors", "anchor_refs"):
                removed[f"/technical_review/levels/{i}/{k}"] = (
                    "OWNER_ANCHORS_RETAINED_WITH_POOL_HASH"
                )
        elif z["kind"] == "dynamic":
            source = dict(line=z["line"], known=z["known"])
        else:
            source = {k: v for k, v in z.items() if k not in ("kind", "low", "high", "frame")}
        review["levels"][i] = [
            z["frame"],
            z["kind"],
            z["low"],
            z["high"] if z["low"] != z["high"] else None,
            source,
        ]
