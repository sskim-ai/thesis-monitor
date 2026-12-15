"""Dated observations on the owner's completed adjusted rows. No trade decisions."""

from math import isfinite

UP = "BB_36_1.541_UPPER"
MID = "BB_36_1.541_MID"
ENV = "ENV_200_20_LOWER"
MOMENTUM = ("MACD", "MACD_HIST", "MACD_SIGNAL", "RSI14", "VOLUME_RATIO_20")
# Full diameter for describing BB upper-line proximity only. No horizontal
# zone, admission, stop, ranking or trading rule uses this tolerance.
CLUSTER_WIDTH = 0.02


def finite(x):
    return type(x) in (int, float) and isfinite(x)


def _delta(now, prior, key):
    a, b = now.get(key), prior.get(key)
    return round(a - b, 9) if finite(a) and finite(b) else None


def records(period, allowed):
    """Rows already aligned by the Native owner. A hole breaks event continuity."""
    rows = period["rows"]
    dates = [str(row["date"])[:10] for row in rows]
    if not dates or dates != sorted(set(dates)) or dates[-1] != period["completed_as_of"]:
        return []
    values = []
    for day, row in zip(dates, rows):
        o, h, low, c = (row.get(k) for k in ("open", "high", "low", "close"))
        if (
            row.get("bar_state") not in ("COMPLETE", "FINAL", None)
            or not all(finite(v) and v > 0 for v in (o, h, low, c))
            or not low <= min(o, c) <= max(o, c) <= h
        ):
            values.append(None)
            continue
        fields = row.get("indicators") or {}
        values.append(
            dict(
                day=day,
                open=o,
                high=h,
                low=low,
                close=c,
                **{k: fields[k] for k in allowed if finite(fields.get(k))},
            )
        )
    return values


def reaction_history(rows, zone):
    """Directional revisits of a frozen range after it became knowable.

    Count at most one reaction per visit, after leaving on a closing basis.
    A departure on a contact bar and re-entry require separate bars.
    """
    lo, hi, known = zone["low"], zone["high"], zone["known"]
    direction = None
    contact = None
    anchor_days = {k.split(":")[1] for k in zone.get("anchors", ()) if k.count(":") == 2}
    # Historical grouping is descriptive only. The final edges were not
    # tradeable at these pivot dates. Retain an independent post-known count.
    groups = 0
    separated = True
    observed = {"from_above": [], "from_below": []}
    touches = 0
    latest = None
    for bar in rows:
        if not bar:
            direction = contact = None
            continue
        day, close = bar["day"], bar["close"]
        if day <= known:
            if day in anchor_days:
                groups += int(separated)
                separated = False
            elif close > hi or close < lo:
                separated = True
        if day < known:
            continue
        side = "from_above" if close > hi else "from_below" if close < lo else None
        intersects = bar["low"] <= hi and bar["high"] >= lo
        if day > known and intersects:
            latest = day
            touches += 1
            if direction and not contact:
                contact = day
        if side:
            if contact and direction == side:
                observed[side].append([contact, day])
            # A fresh reaction needs an intervening bar outside the range.
            if not intersects:
                direction = side
            elif contact or direction != side:
                direction = None
            contact = None
    return dict(
        retrospective_visits=groups,
        touched_bars=touches,
        last_contact=latest,
        **{k: dict(count=len(v), last=v[-1]) for k, v in observed.items() if v},
    )


def _groups(row, names):
    groups, group = [], []
    for v, key in sorted((row[k], k) for k in names if finite(row.get(k)) and row[k] > 0):
        if group and v > group[0][0] * (1 + CLUSTER_WIDTH):
            if len(group) > 1:
                groups.append(tuple(sorted(k for _, k in group)))
            group = []
        group.append((v, key))
    if len(group) > 1:
        groups.append(tuple(sorted(k for _, k in group)))
    return groups


def _bounds(row, names):
    values = [row.get(k, 0) for k in names]
    return [min(values), max(values)] if all(finite(v) and v > 0 for v in values) else None


def _position(close, bounds):
    return "above" if close > bounds[1] else "below" if close < bounds[0] else "inside"


def _event(row, bounds, kind, previous=None, old=None):
    result = dict(day=row["day"], kind=kind, range=bounds, close=row["close"])
    if previous and old:
        result.update(
            price_delta=_delta(row, previous, "close"), upper_delta=round(bounds[1] - old[1], 9)
        )
    return result


def band_path(rows, names):
    """Track fixed members across dispersion. Simultaneous changes have no intrabar order."""
    live, ended, prior, cross, last = {}, [], None, None, None
    uppers = [k for k in names if k.startswith("BB_") and k.endswith("_UPPER")]
    for row in rows:
        if not row:
            live.clear()
            prior = last = cross = None
            continue
        groups = _groups(row, uppers)
        if prior and all(finite(b.get(k)) and b[k] > 0 for b in (row, prior) for k in (UP, ENV)):
            before, after = prior[UP] - prior[ENV], row[UP] - row[ENV]
            if before <= 0 < after or before >= 0 > after:
                cross = dict(
                    day=row["day"],
                    direction="up" if after > 0 else "down",
                    close=row["close"],
                    price_delta=_delta(row, prior, "close"),
                    above_upper=row["close"] > row[UP],
                    above_env=row["close"] > row[ENV],
                )
        else:
            cross = None
        if prior and all(finite(b.get(k)) and b[k] > 0 for b in (row, prior) for k in (UP, MID)):
            last = dict(
                upper_delta=_delta(row, prior, UP),
                mid_delta=_delta(row, prior, MID),
                half_width_delta=round((row[UP] - row[MID]) - (prior[UP] - prior[MID]), 9),
                price_delta=_delta(row, prior, "close"),
            )
        else:
            last = None
        for members in list(live):
            if not _bounds(row, members) or any(
                g != members and set(g).intersection(members) for g in groups
            ):
                prev = live.pop(members)
                ended.append(
                    dict(
                        members=list(members),
                        through=prev["current"]["day"],
                        reason="replaced" if _bounds(row, members) else "missing",
                        last=prev["events"][-1:],
                    )
                )
        for members in groups:
            if members not in live:
                formed = _event(row, _bounds(row, members), "formed")
                live[members] = dict(
                    members=list(members),
                    initial=formed,
                    events=[],
                    event_count=0,
                    compact=True,
                    active=False,
                )
        for members, ep in live.items():
            now = _bounds(row, members)
            old = _bounds(prior, members) if prior else None
            close = row["close"]
            compact = members in groups
            if compact != ep["compact"]:
                ep["spacing_change"] = dict(
                    day=row["day"], state="reformed" if compact else "dispersed"
                )
                ep["compact"] = compact
            kind = None
            if old:
                if ep["active"]:
                    if close < now[0]:
                        kind = "failed"
                        ep["active"] = False
                    elif row["low"] <= now[1] and row["high"] >= now[0] and close >= now[1]:
                        kind = "retested"
                    elif close < now[1]:
                        kind = "inside_again"
                elif close > now[1] and prior["close"] <= old[1]:
                    kind = "reclaimed" if "first_break" in ep else "crossed_up"
                    ep["active"] = True
            if kind:
                event = _event(row, now, kind, prior, old)
                if kind in ("crossed_up", "reclaimed"):
                    event["price_rose"] = close > prior["close"]
                    event["cleared_prior_upper"] = close > old[1]
                    event["bar_low"] = row["low"]
                    ep.setdefault("first_break", event)
                    ep["latest_cross"] = event
                if kind == "failed":
                    ep["last_failure"] = event
                if kind == "retested":
                    ep["last_test"] = dict(day=row["day"], low=row["low"], high=row["high"])
                if kind not in ("inside_again", "retested") or ep.get("last_kind") != kind:
                    ep["events"].append(event)
                    ep["event_count"] += 1
            ep["last_kind"] = kind
            ep["current"] = dict(
                day=row["day"],
                range=now,
                close=close,
                dynamic=_position(close, now),
                initial=_position(close, ep["initial"]["range"]),
            )
            if "latest_cross" in ep:
                ep["current"]["at_cross"] = _position(close, ep["latest_cross"]["range"])
        prior = row
    for ep in live.values():
        ep.pop("last_kind")
        ep["events"] = ep["events"][-4:]
        ep["earlier_events_omitted"] = ep["event_count"] - len(ep["events"])
    return dict(
        bb36=last,
        last_upper_env_cross=cross,
        clusters=list(live.values()),
        closed_count=len(ended),
        last_closed=ended[-1:],
    )


def _momentum(row, prev):
    return dict(
        day=row["day"],
        low=row["low"],
        close=row["close"],
        candle="up"
        if row["close"] > row["open"]
        else "down"
        if row["close"] < row["open"]
        else "flat",
        vs_env=round(row["close"] - row[ENV], 8),
        volume_ratio=row.get("VOLUME_RATIO_20"),
        delta={k: _delta(row, prev, k) for k in ("close", *MOMENTUM)},
    )


def envelope_path(rows):
    """A historical turn, a later base hold and present momentum are distinct."""
    prior, wave, failed, history = None, None, None, []
    for row in rows:
        if not row or not finite(row.get(ENV)) or row[ENV] <= 0:
            prior = wave = failed = None
            history.clear()
            continue
        c, low, day = row["close"], row["low"], row["day"]
        below = c < row[ENV]
        if wave:
            lost = low < wave["low"]
            relapse = below and "reclaim" in wave
            if lost or relapse:
                prior_below = "first_close_below" in wave and "reclaim" not in wave
                failed = dict(
                    low_day=wave["low_day"],
                    low=wave["low"],
                    day=day,
                    undercut=lost,
                    close_lost=c < wave["low"],
                    env_relapse=relapse,
                    early=wave.get("early", {}).get("day"),
                    reclaim=wave.get("reclaim"),
                )
                if wave.get("early") or wave.get("reclaim") or wave.get("hold"):
                    history.append(failed)
                wave = None
                if lost and prior_below and not below:
                    # Same-bar undercut + return. No claim about the order or
                    # a recovery based on the newly formed low.
                    failed["returned_above_env_on_undercut_bar"] = True
        if not wave and (below or low < row[ENV]):
            wave = dict(
                low_day=day,
                low=low,
                origin="close_below" if below else "intrabar_only",
                bars_since=0,
            )
        if wave:
            if wave["low_day"] < day:
                wave["bars_since"] += 1
                if wave["bars_since"] == 2:
                    wave["hold"] = day
                if (
                    below
                    and low > wave["low"]
                    and c > prior["close"]
                    and any((_delta(row, prior, k) or 0) > 0 for k in ("MACD", "MACD_HIST"))
                ):
                    wave.setdefault("early", _momentum(row, prior))
                    wave["last_attempt"] = day
            if below:
                wave.setdefault("first_close_below", day)
            elif "first_close_below" in wave and "reclaim" not in wave:
                wave["reclaim"] = dict(
                    day=day, low=low, close=c, price_delta=_delta(row, prior, "close")
                )
        if wave or history:
            current = _momentum(row, prior or {})
        prior = row
    if not wave and not history:
        return None
    return dict(
        wave=wave,
        last_failure=history[-1] if history else None,
        earlier_failures_omitted=max(0, len(history) - 1),
        latest=current,
    )


def low_context(bars, pivots, event_day=None):
    """Keep timing of the pivot, its confirmation and any subsequent breach."""
    valid = {r["day"]: r for r in bars if r}
    lows = sorted(
        (
            p
            for p in pivots
            if p["kind"] == "low"
            and p["day"] in valid
            and p["confirmed"] in valid
            and p["day"] <= p["confirmed"]
            and abs(valid[p["day"]]["low"] - p["price"]) < 1e-6
        ),
        key=lambda p: p["day"],
    )

    def describe(p):
        later = [r for r in bars if r and r["day"] > p["confirmed"]]
        return dict(
            day=p["day"],
            known=p["confirmed"],
            low=p["price"],
            undercut=next((r["day"] for r in later if r["low"] < p["price"]), None),
            close_lost=next((r["day"] for r in later if r["close"] < p["price"]), None),
        )

    result = {}
    if lows:
        result["latest"] = describe(lows[-1])
    if event_day and event_day in valid:
        result["event_low"] = dict(day=event_day, low=valid[event_day]["low"])
        known = [p for p in lows if p["confirmed"] <= event_day]
        if known:
            result["known_at_event"] = describe(known[-1])
    return result
