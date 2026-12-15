from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import date
from statistics import median
from typing import Literal, Mapping, Sequence

from app.schemas.thesis import InvestorSupplyContext


ALGORITHM_VERSION = "ohlcv-structure-v2"
Timeframe = Literal["daily", "weekly", "monthly"]
PivotKind = Literal["low", "high"]
SwingKind = Literal["low", "high"]


@dataclass(frozen=True)
class StructureBar:
    index: int
    date: str
    open: float
    high: float
    low: float
    close: float
    volume: float | None = None


@dataclass(frozen=True)
class NormalizedBarSeries:
    timeframe: Timeframe
    bars: tuple[StructureBar, ...]
    lookback_start_date: str | None
    lookback_end_date: str | None
    source_count: int
    actual_count: int
    price_basis: str


@dataclass(frozen=True)
class LocalPivot:
    index: int
    date: str
    price: float
    kind: PivotKind
    timeframe: Timeframe
    prominence: float
    min_required: float
    atr: float
    volume: float | None
    validated: bool = True
    confirmation_bar: str | None = None


@dataclass(frozen=True)
class MajorSwing:
    index: int
    date: str
    price: float
    kind: SwingKind
    timeframe: Timeframe
    threshold: float
    atr: float
    pct_threshold: float
    bars_since_previous: int
    confirmed_at: str


@dataclass(frozen=True)
class LocalPivotConfig:
    left: int
    right: int
    confirmation_horizon: int
    prominence_pct: float
    prominence_atr: float
    merge_pct: float
    padding_pct: float
    width_cap_pct: float
    box_width_pct: float
    box_lookback: int


@dataclass(frozen=True)
class MajorSwingConfig:
    pct_threshold: float
    atr_multiple: float
    min_leg_bars: int
    lookback: int


LOCAL_CONFIG: dict[Timeframe, LocalPivotConfig] = {
    "daily": LocalPivotConfig(5, 5, 10, 0.02, 1.0, 0.0175, 0.003, 0.05, 0.10, 20),
    "weekly": LocalPivotConfig(3, 3, 5, 0.03, 1.25, 0.0225, 0.005, 0.07, 0.125, 12),
    "monthly": LocalPivotConfig(2, 2, 3, 0.05, 1.5, 0.03, 0.0075, 0.10, 0.175, 6),
}

MAJOR_CONFIG: dict[Timeframe, MajorSwingConfig] = {
    "daily": MajorSwingConfig(0.08, 2.5, 10, 300),
    "weekly": MajorSwingConfig(0.12, 2.5, 4, 156),
    "monthly": MajorSwingConfig(0.18, 2.0, 2, 60),
}

LOCAL_PIVOT_LOOKBACKS = {"daily": 300, "weekly": 120, "monthly": 60}

_RECENCY = {
    "daily": ((20, 2), (60, 1)),
    "weekly": ((8, 2), (20, 1)),
    "monthly": ((3, 2), (6, 1)),
}

_HIGHER_TIMEFRAMES: dict[Timeframe, tuple[Timeframe, ...]] = {
    "daily": ("weekly", "monthly"),
    "weekly": ("monthly",),
    "monthly": (),
}

_LOWER_TIMEFRAMES: dict[Timeframe, tuple[Timeframe, ...]] = {
    "daily": (),
    "weekly": ("daily",),
    "monthly": ("daily", "weekly"),
}


def _number(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        result = float(value)
        return result if math.isfinite(result) else None
    return None


def _round(value: float | None) -> float | None:
    return round(value, 6) if value is not None and math.isfinite(value) else None


def normalize_structure_bars(
    raw_bars: Sequence[Mapping[str, object]],
    *,
    lookback: int | None = None,
) -> list[StructureBar]:
    normalized: list[tuple[date, Mapping[str, object]]] = []
    for raw in raw_bars:
        if not isinstance(raw, Mapping):
            raise TypeError("OHLCV structure engines require raw bar mappings")
        raw_date = str(raw.get("date") or "")[:10]
        try:
            parsed_date = date.fromisoformat(raw_date)
        except ValueError:
            continue
        values = [_number(raw.get(key)) for key in ("open", "high", "low", "close")]
        if any(value is None or value <= 0 for value in values):
            continue
        open_price, high, low, close = (float(value) for value in values if value is not None)
        if high < low or high < max(open_price, close) or low > min(open_price, close):
            continue
        normalized.append((parsed_date, raw))
    normalized.sort(key=lambda item: item[0])
    if lookback is not None:
        normalized = normalized[-lookback:]
    return [
        StructureBar(
            index=index,
            date=parsed_date.isoformat(),
            open=float(raw["open"]),
            high=float(raw["high"]),
            low=float(raw["low"]),
            close=float(raw["close"]),
            volume=_number(raw.get("volume")),
        )
        for index, (parsed_date, raw) in enumerate(normalized)
    ]


def normalize_bar_series(
    raw_bars: Sequence[Mapping[str, object]],
    timeframe: Timeframe,
    *,
    lookback: int,
    price_basis: str = "adjusted_close",
) -> NormalizedBarSeries:
    full_bars = normalize_structure_bars(raw_bars)
    selected = full_bars[-lookback:]
    bars = tuple(
        StructureBar(
            index=index,
            date=bar.date,
            open=bar.open,
            high=bar.high,
            low=bar.low,
            close=bar.close,
            volume=bar.volume,
        )
        for index, bar in enumerate(selected)
    )
    return NormalizedBarSeries(
        timeframe=timeframe,
        bars=bars,
        lookback_start_date=bars[0].date if bars else None,
        lookback_end_date=bars[-1].date if bars else None,
        source_count=len(raw_bars),
        actual_count=len(bars),
        price_basis=price_basis,
    )


def calc_wilder_atr(
    raw_bars: Sequence[Mapping[str, object]] | Sequence[StructureBar],
    period: int = 14,
) -> list[float | None]:
    if not raw_bars or period <= 0:
        return []
    bars = (
        list(raw_bars)
        if isinstance(raw_bars[0], StructureBar)
        else normalize_structure_bars(raw_bars)  # type: ignore[arg-type]
    )
    true_ranges: list[float] = []
    for index, bar in enumerate(bars):
        previous_close = bars[index - 1].close if index else bar.close
        true_ranges.append(
            max(
                bar.high - bar.low,
                abs(bar.high - previous_close),
                abs(bar.low - previous_close),
            )
        )
    values: list[float | None] = [None] * len(bars)
    if len(bars) < period:
        return values
    current = sum(true_ranges[:period]) / period
    values[period - 1] = current
    for index in range(period, len(bars)):
        current = (current * (period - 1) + true_ranges[index]) / period
        values[index] = current
    return values


def _tie_winner(
    bars: Sequence[StructureBar],
    indices: Sequence[int],
) -> int:
    max_volume = max((bars[index].volume or 0.0) for index in indices)
    volume_winners = [
        index for index in indices if (bars[index].volume or 0.0) == max_volume
    ]
    midpoint = (min(indices) + max(indices)) / 2
    return min(volume_winners, key=lambda index: (abs(index - midpoint), index))


def detect_local_pivots(
    raw_bars: Sequence[Mapping[str, object]],
    timeframe: Timeframe,
) -> list[LocalPivot]:
    config = LOCAL_CONFIG[timeframe]
    bars = normalize_structure_bars(raw_bars, lookback=LOCAL_PIVOT_LOOKBACKS[timeframe])
    atr = calc_wilder_atr(bars)
    pivots: list[LocalPivot] = []
    for index in range(config.left, len(bars) - config.right):
        atr_value = atr[index]
        if atr_value is None:
            continue
        start = index - config.left
        stop = index + config.right + 1
        for kind in ("low", "high"):
            prices = [getattr(bar, kind) for bar in bars[start:stop]]
            candidate = min(prices) if kind == "low" else max(prices)
            price = getattr(bars[index], kind)
            if price != candidate:
                continue
            tied = [
                candidate_index
                for candidate_index in range(start, stop)
                if getattr(bars[candidate_index], kind) == candidate
            ]
            if index != _tie_winner(bars, tied):
                continue
            horizon = config.confirmation_horizon
            left_bars = bars[max(0, index - horizon):index]
            right_bars = bars[index + 1:min(len(bars), index + horizon + 1)]
            if not left_bars or not right_bars:
                continue
            if kind == "low":
                prominence = min(
                    max(bar.high for bar in left_bars) - price,
                    max(bar.high for bar in right_bars) - price,
                )
            else:
                prominence = min(
                    price - min(bar.low for bar in left_bars),
                    price - min(bar.low for bar in right_bars),
                )
            minimum = max(price * config.prominence_pct, atr_value * config.prominence_atr)
            if prominence + 1e-12 < minimum:
                continue
            pivots.append(
                LocalPivot(
                    index=index,
                    date=bars[index].date,
                    price=price,
                    kind=kind,  # type: ignore[arg-type]
                    timeframe=timeframe,
                    prominence=prominence,
                    min_required=minimum,
                    atr=atr_value,
                    volume=bars[index].volume,
                    confirmation_bar=bars[max(index + config.right, next(
                        i for i in range(index + 1, index + len(right_bars) + 1)
                        if ((bars[i].high - price if kind == "low" else price - bars[i].low)
                            + 1e-12 >= minimum)))].date,
                )
            )
    return sorted(pivots, key=lambda item: (item.index, item.kind))


def _split_wide_group(
    group: list[LocalPivot],
    timeframe: Timeframe,
) -> list[list[LocalPivot]]:
    config = LOCAL_CONFIG[timeframe]
    prices = [pivot.price for pivot in group]
    center = median(prices)
    atr_value = median([pivot.atr for pivot in group])
    padding = max(atr_value * 0.25, center * config.padding_pct)
    width = max(prices) + padding - (min(prices) - padding)
    if center <= 0 or width / center <= config.width_cap_pct or len(group) < 2:
        return [group]
    ordered = sorted(group, key=lambda item: (item.price, item.date))
    gaps = [ordered[index + 1].price - ordered[index].price for index in range(len(ordered) - 1)]
    split_at = max(range(len(gaps)), key=lambda index: (gaps[index], -index)) + 1
    return [
        *_split_wide_group(ordered[:split_at], timeframe),
        *_split_wide_group(ordered[split_at:], timeframe),
    ]


def _recency_score(timeframe: Timeframe, bars_ago: int) -> int:
    for maximum, score in _RECENCY[timeframe]:
        if bars_ago <= maximum:
            return score
    return 0


def build_price_zones(
    pivots: Sequence[LocalPivot],
    timeframe: Timeframe,
    *,
    bar_count: int,
) -> list[dict[str, object]]:
    config = LOCAL_CONFIG[timeframe]
    zones: list[dict[str, object]] = []
    for kind in ("low", "high"):
        ordered = sorted(
            (pivot for pivot in pivots if pivot.kind == kind),
            key=lambda item: (item.price, item.date),
        )
        groups: list[list[LocalPivot]] = []
        current: list[LocalPivot] = []
        for pivot in ordered:
            if not current:
                current = [pivot]
                continue
            center = median(item.price for item in current)
            atr_value = median([item.atr for item in [*current, pivot]])
            tolerance = max(center * config.merge_pct, atr_value * 0.5)
            if abs(pivot.price - center) <= tolerance:
                current.append(pivot)
            else:
                groups.extend(_split_wide_group(current, timeframe))
                current = [pivot]
        if current:
            groups.extend(_split_wide_group(current, timeframe))
        for group in groups:
            prices = [pivot.price for pivot in group]
            center = float(median(prices))
            atr_value = float(median([pivot.atr for pivot in group]))
            padding = max(atr_value * 0.25, center * config.padding_pct)
            latest_index = max(pivot.index for pivot in group)
            reaction_score = min(4, len(group))
            recency_score = _recency_score(timeframe, max(0, bar_count - 1 - latest_index))
            zones.append(
                {
                    "zone_low": _round(min(prices) - padding),
                    "zone_high": _round(max(prices) + padding),
                    "center": _round(center),
                    "pivot_type": kind,
                    "pivot_count": len(group),
                    "reaction_count": len(group),
                    "timeframe": timeframe,
                    "atr": _round(atr_value),
                    "padding": _round(padding),
                    "score": reaction_score + recency_score,
                    "reaction_score": reaction_score,
                    "recency_score": recency_score,
                    "higher_timeframe_score": 0,
                    "bollinger_overlap": False,
                    "fibonacci_overlap": False,
                    "strength": "Weak",
                    "pivot_dates": [pivot.date for pivot in group],
                    "pivot_prices": [_round(pivot.price) for pivot in group],
                    "latest_reaction_date": max(pivot.date for pivot in group),
                    "confirmation_bar": (max(p.confirmation_bar for p in group)
                                         if all(p.confirmation_bar for p in group) else None),
                }
            )
    return zones


def _zones_overlap(first: Mapping[str, object], second: Mapping[str, object]) -> bool:
    first_center = float(first["center"])
    second_center = float(second["center"])
    first_atr = float(first.get("atr") or 0)
    tolerance = max(first_center * 0.01, first_atr * 0.5)
    return abs(first_center - second_center) <= tolerance


def score_price_zones(
    zones_by_timeframe: Mapping[str, Sequence[Mapping[str, object]]],
    *,
    bollinger_values: Sequence[float] = (),
    fibonacci_values: Sequence[float] = (),
) -> list[dict[str, object]]:
    scored: list[dict[str, object]] = []
    for timeframe in ("daily", "weekly", "monthly"):
        for original in zones_by_timeframe.get(timeframe, []):
            zone = dict(original)
            higher_overlaps = 0
            for other_timeframe in _HIGHER_TIMEFRAMES[timeframe]:
                if any(
                    _zones_overlap(zone, other)
                    for other in zones_by_timeframe.get(other_timeframe, [])
                ):
                    higher_overlaps += 1
            lower_overlaps = sum(
                any(
                    _zones_overlap(zone, other)
                    for other in zones_by_timeframe.get(other_timeframe, [])
                )
                for other_timeframe in _LOWER_TIMEFRAMES[timeframe]
            )
            higher_score = (
                3 if higher_overlaps >= 2 else 2 if higher_overlaps == 1 else 0
            )
            center = float(zone["center"])
            atr_value = float(zone.get("atr") or 0)
            overlap_tolerance = max(center * 0.01, atr_value * 0.5)
            bollinger = any(
                float(zone["zone_low"]) <= value <= float(zone["zone_high"])
                or abs(value - center) <= overlap_tolerance
                for value in bollinger_values
            )
            fibonacci = any(
                float(zone["zone_low"]) <= value <= float(zone["zone_high"])
                or abs(value - center) <= overlap_tolerance
                for value in fibonacci_values
            )
            score = int(zone["reaction_score"]) + int(zone["recency_score"])
            score += higher_score + (2 if bollinger else 0) + (1 if fibonacci else 0)
            zone.update(
                {
                    "higher_timeframe_score": higher_score,
                    "higher_timeframe_overlap_count": higher_overlaps,
                    "lower_timeframe_overlap_count": lower_overlaps,
                    "bollinger_overlap": bollinger,
                    "fibonacci_overlap": fibonacci,
                    "score": min(12, score),
                    "strength": "Strong" if score >= 8 else "Medium" if score >= 5 else "Weak",
                }
            )
            scored.append(zone)
    return scored


def classify_price_zones(
    zones: Sequence[Mapping[str, object]],
    current_price: float,
) -> dict[str, list[dict[str, object]]]:
    result: dict[str, list[dict[str, object]]] = {
        "support": [],
        "resistance": [],
        "active": [],
    }
    low_zones = sorted(
        (
            zone
            for zone in zones
            if zone.get("pivot_type") == "low"
            and float(zone["zone_low"]) <= current_price
        ),
        key=lambda item: float(item["center"]),
        reverse=True,
    )
    support_ranks = {id(zone): index + 1 for index, zone in enumerate(low_zones)}
    for original in zones:
        zone = dict(original)
        low = float(zone["zone_low"])
        high = float(zone["zone_high"])
        if zone.get("pivot_type") == "low":
            zone["support_rank"] = support_ranks.get(id(original))
        if high < current_price:
            zone["distance_pct"] = _round((current_price - high) / current_price * 100)
            result["support"].append(zone)
        elif low > current_price:
            zone["distance_pct"] = _round((low - current_price) / current_price * 100)
            result["resistance"].append(zone)
        else:
            zone["distance_to_lower_pct"] = _round((current_price - low) / current_price * 100)
            zone["distance_to_upper_pct"] = _round((high - current_price) / current_price * 100)
            result["active"].append(zone)
    result["support"].sort(key=lambda item: current_price - float(item["zone_high"]))
    result["resistance"].sort(key=lambda item: float(item["zone_low"]) - current_price)
    result["active"].sort(key=lambda item: abs(float(item["center"]) - current_price))
    return result


def detect_boxes(
    raw_bars: Sequence[Mapping[str, object]],
    zones: Sequence[Mapping[str, object]],
    timeframe: Timeframe,
) -> list[dict[str, object]]:
    config = LOCAL_CONFIG[timeframe]
    bars = normalize_structure_bars(raw_bars, lookback=config.box_lookback)
    if len(bars) < config.box_lookback or len(zones) < 2:
        return []
    ordered = sorted(zones, key=lambda item: float(item["center"]))
    boxes: list[dict[str, object]] = []
    for lower_index, lower in enumerate(ordered[:-1]):
        for upper in ordered[lower_index + 1:]:
            if lower.get("pivot_type") != "low" or upper.get("pivot_type") != "high":
                continue
            box_low = float(lower["center"])
            box_high = float(upper["center"])
            center = (box_low + box_high) / 2
            if center <= 0 or (box_high - box_low) / center > config.box_width_pct:
                continue
            closes_inside = sum(box_low <= bar.close <= box_high for bar in bars)
            inside_ratio = closes_inside / len(bars)
            lower_tolerance = max(box_low * 0.005, float(lower.get("atr") or 0) * 0.25)
            upper_tolerance = max(box_high * 0.005, float(upper.get("atr") or 0) * 0.25)
            lower_touches = sum(abs(bar.low - box_low) <= lower_tolerance for bar in bars)
            upper_touches = sum(abs(bar.high - box_high) <= upper_tolerance for bar in bars)
            if inside_ratio < 0.60 or lower_touches < 2 or upper_touches < 2:
                continue
            boxes.append(
                {
                    "timeframe": timeframe,
                    "box_low": _round(box_low),
                    "box_high": _round(box_high),
                    "width_pct": _round((box_high - box_low) / center * 100),
                    "inside_close_ratio": _round(inside_ratio),
                    "lower_reactions": lower_touches,
                    "upper_reactions": upper_touches,
                    "confirmation_bars": len(bars),
                }
            )
    boxes.sort(key=lambda item: (-float(item["inside_close_ratio"]), float(item["width_pct"])))
    return boxes[:3]


def _major_threshold(
    price: float,
    atr_value: float,
    config: MajorSwingConfig,
) -> float:
    return max(price * config.pct_threshold, atr_value * config.atr_multiple)


def detect_major_swings(
    raw_bars: Sequence[Mapping[str, object]],
    timeframe: Timeframe,
) -> list[MajorSwing]:
    if raw_bars and not isinstance(raw_bars[0], Mapping):
        raise TypeError("OHLCV structure engines require raw bar mappings")
    series = normalize_bar_series(
        raw_bars,
        timeframe,
        lookback=MAJOR_CONFIG[timeframe].lookback,
    )
    return detect_major_swings_from_normalized_bars(series)


def detect_major_swings_from_normalized_bars(
    series: NormalizedBarSeries,
) -> list[MajorSwing]:
    timeframe = series.timeframe
    config = MAJOR_CONFIG[timeframe]
    bars = list(series.bars)
    atr = calc_wilder_atr(bars)
    if len(bars) < 14 or atr[13] is None:
        return []
    start = 13
    min_index = max_index = start
    direction: Literal["up", "down"] | None = None
    candidate_index = start
    swings: list[MajorSwing] = []

    def add_swing(index: int, kind: SwingKind, confirmed_index: int) -> None:
        atr_value = atr[index]
        if atr_value is None:
            return
        price = bars[index].high if kind == "high" else bars[index].low
        bars_since_previous = (
            abs(index - swings[-1].index)
            if swings
            else abs(confirmed_index - index)
        )
        swings.append(
            MajorSwing(
                index=index,
                date=bars[index].date,
                price=price,
                kind=kind,
                timeframe=timeframe,
                threshold=_major_threshold(price, atr_value, config),
                atr=atr_value,
                pct_threshold=config.pct_threshold,
                bars_since_previous=bars_since_previous,
                confirmed_at=bars[confirmed_index].date,
            )
        )

    for index in range(start + 1, len(bars)):
        bar = bars[index]
        if direction is None:
            if bar.low < bars[min_index].low:
                min_index = index
            if bar.high > bars[max_index].high:
                max_index = index
            min_atr = atr[min_index]
            max_atr = atr[max_index]
            up_ready = (
                min_atr is not None
                and index - min_index >= config.min_leg_bars
                and bar.close - bars[min_index].low
                >= _major_threshold(bars[min_index].low, min_atr, config)
            )
            down_ready = (
                max_atr is not None
                and index - max_index >= config.min_leg_bars
                and bars[max_index].high - bar.close
                >= _major_threshold(bars[max_index].high, max_atr, config)
            )
            if up_ready and (not down_ready or min_index <= max_index):
                add_swing(min_index, "low", index)
                direction = "up"
                candidate_index = index
            elif down_ready:
                add_swing(max_index, "high", index)
                direction = "down"
                candidate_index = index
            continue
        if direction == "up":
            if bar.high > bars[candidate_index].high:
                candidate_index = index
            candidate_atr = atr[candidate_index]
            if (
                candidate_atr is not None
                and candidate_index - swings[-1].index >= config.min_leg_bars
                and bars[candidate_index].high - bar.close
                >= _major_threshold(bars[candidate_index].high, candidate_atr, config)
            ):
                add_swing(candidate_index, "high", index)
                direction = "down"
                candidate_index = index
        else:
            if bar.low < bars[candidate_index].low:
                candidate_index = index
            candidate_atr = atr[candidate_index]
            if (
                candidate_atr is not None
                and candidate_index - swings[-1].index >= config.min_leg_bars
                and bar.close - bars[candidate_index].low
                >= _major_threshold(bars[candidate_index].low, candidate_atr, config)
            ):
                add_swing(candidate_index, "low", index)
                direction = "up"
                candidate_index = index
    return swings


def _swing_dict(swing: MajorSwing) -> dict[str, object]:
    value = asdict(swing)
    value["price"] = _round(swing.price)
    value["threshold"] = _round(swing.threshold)
    value["atr"] = _round(swing.atr)
    return value


def select_major_anchors(
    major_swings: Sequence[MajorSwing],
    series: NormalizedBarSeries,
) -> dict[str, object]:
    alignment = validate_major_swing_alignment(major_swings, series)
    if not major_swings:
        return {
            "major_base_low": None,
            "breakout_start": None,
            "first_higher_low": None,
            "dominant_major_high": None,
            "recent_major_high": None,
            "alignment": alignment,
        }
    if alignment["valid"] is not True:
        return {
            "major_base_low": None,
            "breakout_start": None,
            "first_higher_low": None,
            "dominant_major_high": None,
            "recent_major_high": None,
            "alignment": alignment,
        }
    bars = list(series.bars)
    base_candidates: list[MajorSwing] = []
    for candidate in (swing for swing in major_swings if swing.kind == "low"):
        previous_highs = [
            swing for swing in major_swings if swing.kind == "high" and swing.index < candidate.index
        ]
        later_highs = [
            swing for swing in major_swings if swing.kind == "high" and swing.index > candidate.index
        ]
        if not previous_highs or not later_highs:
            continue
        dominant = max(later_highs, key=lambda item: item.price)
        rise = dominant.price - candidate.price
        broke_previous = any(
            bar.index > candidate.index and bar.close > previous_highs[-1].price for bar in bars
        )
        if rise >= max(candidate.price * 0.20, candidate.atr * 4) and broke_previous:
            base_candidates.append(candidate)
    major_base = (
        min(base_candidates, key=lambda item: (item.price, item.index))
        if base_candidates
        else None
    )

    breakout_start: MajorSwing | None = None
    breakout_signal_index: int | None = None
    breakout_volume_ratio: float | None = None
    if series.timeframe == "weekly":
        for index in range(20, len(bars)):
            if bars[index].close <= max(bar.close for bar in bars[index - 20:index]):
                continue
            preceding_lows = [
                swing
                for swing in major_swings
                if swing.kind == "low" and swing.index < index
            ]
            if preceding_lows:
                breakout_start = preceding_lows[-1]
                breakout_signal_index = index
                prior_volumes = [bar.volume for bar in bars[index - 20:index]]
                current_volume = bars[index].volume
                if (
                    current_volume is not None
                    and current_volume >= 0
                    and all(volume is not None and volume >= 0 for volume in prior_volumes)
                ):
                    average_volume = sum(float(volume) for volume in prior_volumes) / 20
                    breakout_volume_ratio = (
                        current_volume / average_volume if average_volume > 0 else None
                    )
                else:
                    breakout_volume_ratio = None

    first_higher_low: MajorSwing | None = None
    if major_base is not None:
        previous_high: MajorSwing | None = None
        for swing in major_swings:
            if swing.index <= major_base.index:
                continue
            if swing.kind == "high":
                previous_high = swing
                continue
            if swing.price <= major_base.price * 1.05 or previous_high is None:
                continue
            later_break = any(
                later.kind == "high"
                and later.index > swing.index
                and later.price > previous_high.price
                for later in major_swings
            )
            if later_break:
                first_higher_low = swing
                break

    anchor_start = major_base or breakout_start
    later_highs = [
        swing
        for swing in major_swings
        if swing.kind == "high" and (anchor_start is None or swing.index > anchor_start.index)
    ]
    dominant_high = max(later_highs, key=lambda item: item.price) if later_highs else None
    recent_high = later_highs[-1] if later_highs else None

    def anchor_value(
        swing: MajorSwing | None,
        anchor_type: str,
        confidence: str,
        *,
        selection_reason: Sequence[str],
        blocking_unknowns: Sequence[str] = (),
    ) -> dict[str, object] | None:
        if swing is None:
            return None
        return {
            "anchor_type": anchor_type,
            "index": swing.index,
            "price": _round(swing.price),
            "date": swing.date,
            "timeframe": swing.timeframe,
            "confidence": confidence,
            "source": "major_swing_engine",
            "selection_reason": list(selection_reason),
            "blocking_unknowns": list(blocking_unknowns),
        }

    breakout_volume_status = (
        "not_applicable"
        if breakout_signal_index is None
        else "volume_confirmed"
        if breakout_volume_ratio is not None and breakout_volume_ratio >= 1.2
        else "volume_not_confirmed"
        if breakout_volume_ratio is not None
        else "volume_unknown"
    )
    breakout_confidence = (
        "high" if breakout_volume_status == "volume_confirmed" else "medium"
    )

    return {
        "major_base_low": anchor_value(
            major_base,
            "major_base_low",
            "medium",
            selection_reason=(
                "rise_threshold_passed",
                "prior_major_high_broken",
                "pre_base_regime_unverified",
            ),
            blocking_unknowns=("pre_base_regime_unverified",),
        ),
        "breakout_start": anchor_value(
            breakout_start,
            "breakout_start",
            breakout_confidence,
            selection_reason=("20_week_close_breakout", breakout_volume_status),
            blocking_unknowns=(
                ("historical_volume_confirmation_unavailable",)
                if breakout_volume_status == "volume_unknown"
                else ()
            ),
        ),
        "first_higher_low": anchor_value(
            first_higher_low,
            "first_higher_low",
            "high",
            selection_reason=(
                "higher_low_threshold_passed",
                "prior_major_high_broken",
            ),
        ),
        "dominant_major_high": anchor_value(
            dominant_high,
            "dominant_major_high",
            "high",
            selection_reason=("highest_confirmed_major_high_after_anchor",),
        ),
        "recent_major_high": anchor_value(
            recent_high,
            "recent_major_high",
            "high",
            selection_reason=("most_recent_confirmed_major_high_after_anchor",),
        ),
        "breakout_confirmation": {
            "index": breakout_signal_index,
            "date": (
                bars[breakout_signal_index].date
                if breakout_signal_index is not None
                else None
            ),
            "price_condition": (
                "20_week_close_breakout"
                if breakout_signal_index is not None
                else "not_found"
            ),
            "volume_confirmation": breakout_volume_status,
            "volume_ratio_20": _round(breakout_volume_ratio),
        },
        "alignment": alignment,
    }


def validate_major_swing_alignment(
    major_swings: Sequence[MajorSwing],
    series: NormalizedBarSeries,
) -> dict[str, object]:
    mismatches = [
        {
            "index": swing.index,
            "swing_date": swing.date,
            "bar_date": (
                series.bars[swing.index].date
                if 0 <= swing.index < len(series.bars)
                else None
            ),
        }
        for swing in major_swings
        if not (
            swing.timeframe == series.timeframe
            and 0 <= swing.index < len(series.bars)
            and series.bars[swing.index].date == swing.date
        )
    ]
    return {
        "valid": not mismatches,
        "reason": None if not mismatches else "major_swing_index_mismatch",
        "canonical_timeframe": series.timeframe,
        "lookback_start_date": series.lookback_start_date,
        "lookback_end_date": series.lookback_end_date,
        "source_count": series.source_count,
        "actual_count": series.actual_count,
        "price_basis": series.price_basis,
        "mismatches": mismatches,
    }


def build_tentative_elliott_count(
    major_swings: Sequence[MajorSwing],
    anchors: Mapping[str, object],
) -> dict[str, object]:
    alignment = anchors.get("alignment")
    if isinstance(alignment, Mapping) and alignment.get("valid") is not True:
        return {
            "available": False,
            "tentative_count": True,
            "reason": "anchor_index_mismatch",
        }
    base = anchors.get("major_base_low") or anchors.get("breakout_start")
    if not isinstance(base, Mapping):
        return {"available": False, "tentative_count": True, "reason": "major_anchor_unavailable"}
    anchor_index = base.get("index")
    start_date = str(base["date"])
    start_index = next(
        (
            index
            for index, swing in enumerate(major_swings)
            if swing.index == anchor_index
            and swing.date == start_date
            and swing.kind == "low"
        ),
        None,
    )
    if start_index is None:
        return {"available": False, "tentative_count": True, "reason": "anchor_not_in_major_swings"}
    sequence = list(major_swings[start_index:start_index + 6])
    expected = ["low", "high", "low", "high", "low", "high"]
    if len(sequence) < 4 or [swing.kind for swing in sequence] != expected[:len(sequence)]:
        return {"available": False, "tentative_count": True, "reason": "insufficient_major_sequence"}
    if sequence[2].price <= sequence[0].price:
        return {"available": False, "tentative_count": True, "reason": "wave2_broke_wave1_start"}
    if sequence[3].price <= sequence[1].price:
        return {"available": False, "tentative_count": True, "reason": "wave3_not_higher_high"}
    overlap = len(sequence) >= 5 and sequence[4].price <= sequence[1].price
    confidence = "low" if overlap or len(sequence) < 6 else "medium"
    return {
        "available": True,
        "tentative_count": True,
        "confidence": confidence,
        "possible_diagonal": overlap,
        "usable_in_core": confidence != "low",
        "points": [
            {
                "wave": label,
                "date": swing.date,
                "price": _round(swing.price),
                "kind": swing.kind,
                "timeframe": swing.timeframe,
                "source": "major_swing_engine",
            }
            for label, swing in zip(("start", "wave1", "wave2", "wave3", "wave4", "wave5"), sequence)
        ],
        "blocking_unknowns": ["historical_volume_confirmation_unavailable"],
    }


def _fibonacci_set(
    anchor_type: str,
    low: Mapping[str, object] | None,
    high: Mapping[str, object] | None,
) -> dict[str, object] | None:
    if low is None or high is None:
        return None
    low_price = float(low["price"])
    high_price = float(high["price"])
    if high_price <= low_price or str(high["date"]) <= str(low["date"]):
        return None
    price_range = high_price - low_price
    confidence_rank = {"low": 0, "medium": 1, "high": 2}
    low_confidence = str(low["confidence"])
    high_confidence = str(high["confidence"])
    confidence = min(
        (low_confidence, high_confidence),
        key=lambda value: confidence_rank.get(value, -1),
    )
    blocking_unknowns = list(
        dict.fromkeys(
            [
                *list(low.get("blocking_unknowns") or []),
                *list(high.get("blocking_unknowns") or []),
            ]
        )
    )
    return {
        "anchor_type": anchor_type,
        "low_index": low["index"],
        "low_price": _round(low_price),
        "low_date": low["date"],
        "high_index": high["index"],
        "high_price": _round(high_price),
        "high_date": high["date"],
        "timeframe": low["timeframe"],
        "confidence": confidence,
        "source": "major_swing_engine",
        "usable_in_core": confidence == "high",
        "usable_as_context": confidence in {"high", "medium"},
        "usable_as_sole_core_reason": confidence == "high",
        "audit_only": confidence == "low",
        "blocking_unknowns": blocking_unknowns,
        "retracements": {
            str(ratio): _round(high_price - ratio * price_range)
            for ratio in (0.382, 0.5, 0.618)
        },
        "extensions": {
            str(ratio): _round(low_price + ratio * price_range)
            for ratio in (0.618, 1.0, 1.618, 2.618)
        },
    }


def calculate_fibonacci_sets(
    anchors: Mapping[str, object],
    series: NormalizedBarSeries | None = None,
) -> dict[str, dict[str, object]]:
    if series is not None and validate_anchor_alignment(anchors, series)["valid"] is not True:
        return {}
    values: dict[str, dict[str, object]] = {}
    candidates = (
        ("long_term", "major_base_low", "dominant_major_high"),
        ("medium_term", "first_higher_low", "recent_major_high"),
        ("breakout", "breakout_start", "recent_major_high"),
    )
    for name, low_key, high_key in candidates:
        low = anchors.get(low_key)
        high = anchors.get(high_key)
        result = _fibonacci_set(
            name,
            low if isinstance(low, Mapping) else None,
            high if isinstance(high, Mapping) else None,
        )
        if result is not None:
            values[name] = result
    return values


def validate_anchor_alignment(
    anchors: Mapping[str, object],
    series: NormalizedBarSeries,
) -> dict[str, object]:
    mismatches: list[dict[str, object]] = []
    for anchor_type in (
        "major_base_low",
        "breakout_start",
        "first_higher_low",
        "dominant_major_high",
        "recent_major_high",
    ):
        anchor = anchors.get(anchor_type)
        if not isinstance(anchor, Mapping):
            continue
        index = anchor.get("index")
        valid_index = isinstance(index, int) and 0 <= index < len(series.bars)
        bar_date = series.bars[index].date if valid_index else None
        if not (
            valid_index
            and anchor.get("timeframe") == series.timeframe
            and bar_date == anchor.get("date")
        ):
            mismatches.append(
                {
                    "anchor_type": anchor_type,
                    "index": index,
                    "anchor_date": anchor.get("date"),
                    "bar_date": bar_date,
                }
            )
    return {
        "valid": not mismatches,
        "reason": None if not mismatches else "anchor_index_mismatch",
        "mismatches": mismatches,
    }


def classify_supply_context(
    supply: InvestorSupplyContext | Mapping[str, object] | None,
) -> dict[str, object]:
    if supply is None:
        return {"classification": "unavailable", "horizon": None, "confidence": "low"}
    values = supply.model_dump() if isinstance(supply, InvestorSupplyContext) else dict(supply)
    if not values.get("available"):
        return {"classification": "unavailable", "horizon": None, "confidence": "low"}
    horizon: str | None = None
    foreign: float | None = None
    institution: float | None = None
    individual: float | None = None
    for suffix, label in (("_20", "20d"), ("_5", "5d"), ("", "1d")):
        candidate_foreign = _number(values.get(f"foreign_net_buy_qty{suffix}"))
        candidate_institution = _number(values.get(f"institution_net_buy_qty{suffix}"))
        if candidate_foreign is None or candidate_institution is None:
            continue
        horizon = label
        foreign = candidate_foreign
        institution = candidate_institution
        individual = _number(values.get(f"individual_net_buy_qty{suffix}"))
        break
    if horizon is None or foreign is None or institution is None:
        return {"classification": "unavailable", "horizon": None, "confidence": "low"}
    if foreign < 0 and institution < 0:
        classification = "distribution"
    elif foreign > 0 and institution > 0:
        classification = "strong_joint"
    elif foreign > 0:
        classification = "foreign_led"
    elif institution > 0:
        classification = "institution_led"
    elif individual is not None and individual > 0:
        classification = "retail_led"
    else:
        classification = "mixed"
    return {
        "classification": classification,
        "horizon": horizon,
        "confidence": "high" if horizon == "20d" else "medium",
        "foreign": foreign,
        "institution": institution,
        "individual": individual,
    }


def calculate_invalidation(
    support: Mapping[str, object] | None,
    *,
    current_price: float,
    daily_atr: float | None,
    weekly_atr: float | None,
    daily_bars: Sequence[StructureBar],
    weekly_bars: Sequence[StructureBar],
    volume_ratio: float | None,
    supply_classification: str,
    scenario: str = "support_entry",
) -> dict[str, object]:
    if support is None:
        return {"available": False, "reason": "support_unavailable"}
    timeframe = str(support.get("timeframe") or "daily")
    if timeframe == "monthly":
        return {
            "available": False,
            "reason": "monthly_invalidation_contract_undefined",
            "timeframe": "monthly",
            "nearest_support_preserved": True,
        }
    if timeframe not in {"daily", "weekly"}:
        return {
            "available": False,
            "reason": "invalidation_timeframe_unsupported",
            "timeframe": timeframe,
            "nearest_support_preserved": True,
        }
    atr_value = weekly_atr if timeframe == "weekly" else daily_atr
    if atr_value is None:
        return {"available": False, "reason": "atr_unavailable"}
    entry = (
        (float(support["zone_low"]) + float(support["zone_high"])) / 2
        if scenario == "support_entry"
        else current_price
    )
    pct_buffer = 0.015 if timeframe == "weekly" else 0.01
    buffer = max(atr_value * 0.5, entry * pct_buffer)
    invalidation = float(support["zone_low"]) - buffer
    confirmation = support.get("confirmation_bar")
    def after_confirmation(bar, bar_frame):
        if not confirmation:
            return True
        if "weekly" in (bar_frame, timeframe):
            return date.fromisoformat(bar.date).isocalendar()[:2] > date.fromisoformat(confirmation).isocalendar()[:2]
        return bar.date > confirmation

    daily_closes = [bar.close for bar in daily_bars[-2:] if after_confirmation(bar, "daily")]
    hard_daily = len(daily_closes) == 2 and all(close < invalidation for close in daily_closes)
    weekly_close = weekly_bars[-1].close if weekly_bars else None
    # These are comparisons to the *currently selected* support threshold.
    # They do not establish that this support existed at an earlier bar or
    # that a historical above-to-below crossing occurred. Keep the existing
    # hard_* keys for consumers of saved facts, with explicit semantics below.
    hard_weekly = (weekly_close is not None and weekly_close < invalidation
                   and after_confirmation(weekly_bars[-1], "weekly"))
    accelerated = bool(
        daily_bars
        and after_confirmation(daily_bars[-1], "daily")
        and daily_bars[-1].close < invalidation
        and volume_ratio is not None
        and volume_ratio >= 1.2
        and supply_classification == "distribution"
    )
    wick_only = bool(
        daily_bars
        and after_confirmation(daily_bars[-1], "daily")
        and daily_bars[-1].low < invalidation <= daily_bars[-1].close
        and (volume_ratio is None or volume_ratio < 1.2)
    )
    # A completed weekly bar may be labelled by either end or start of week.
    # A later date within that same week therefore cannot establish recovery
    # after it. Only a completed daily bar in a later week can do so.
    evaluation_date = daily_bars[-1].date if daily_bars else None
    weekly_bar_date = weekly_bars[-1].date if weekly_bars else None
    later_daily_period = bool(
        evaluation_date and weekly_bar_date
        and date.fromisoformat(evaluation_date).isocalendar()[:2]
        > date.fromisoformat(weekly_bar_date).isocalendar()[:2]
    )
    current_recovery = "not_reclaimed"
    if timeframe == "weekly" and hard_weekly and later_daily_period and daily_bars[-1].close >= invalidation:
        current_recovery = (
            "support_reclaimed" if daily_bars[-1].close >= float(support["zone_low"])
            else "invalidation_reclaimed"
        )

    # Keep the existing prices and confirmation thresholds, but bind the
    # operational invalidation to the selected support's own timeframe. A
    # prior weekly close below today's daily-support threshold is context, not
    # an automatic veto of a current daily setup. The weekly-selected scenario
    # still requires its own completed weekly confirmation.
    if timeframe == "daily" and accelerated:
        status = "accelerated_invalid"
    elif timeframe == "daily" and hard_daily:
        status = "hard_invalid"
    elif timeframe == "weekly" and hard_weekly:
        status = "recovered_review" if current_recovery != "not_reclaimed" else "hard_invalid"
    elif timeframe == "weekly" and (hard_daily or accelerated):
        status = "lower_timeframe_review"
    else:
        status = "wick_only_review" if wick_only else "intact"
    # An observed crossing of the current fixed band after confirmation is
    # not proof of historical invalidation at a past dynamically computed line.
    observed_reclaim = None
    seen_support = False
    break_date = None
    if confirmation:
        for bar in (daily_bars if timeframe == "daily" else weekly_bars):
            if not after_confirmation(bar, timeframe):
                continue
            if bar.close >= float(support["zone_low"]):
                if break_date:
                    observed_reclaim = {"break_date": break_date, "reclaim_date": bar.date,
                                        "basis": "POST_CONFIRMATION_CURRENT_FIXED_BAND"}
                    break_date = None
                seen_support = True
            elif seen_support:
                break_date = break_date or bar.date
                observed_reclaim = None
    trigger_timeframe = (
        "weekly" if status in {"higher_timeframe_review", "recovered_review"}
        or timeframe == "weekly" and hard_weekly
        else "daily" if hard_daily or accelerated or wick_only else None
    )
    trigger_dates = (
        [weekly_bar_date] if trigger_timeframe == "weekly"
        else [bar.date for bar in daily_bars[-2:]] if hard_daily and not accelerated
        else [evaluation_date] if trigger_timeframe == "daily" else []
    )
    return {
        "available": True,
        "scenario": scenario,
        "timeframe": timeframe,
        "entry": _round(entry),
        "support_low": support["zone_low"],
        "buffer": _round(buffer),
        "price": _round(invalidation),
        "status": status,
        "hard_daily": hard_daily,
        "hard_weekly": hard_weekly,
        "accelerated": accelerated,
        "wick_only": wick_only,
        "comparison_basis": "CURRENT_SELECTED_SUPPORT",
        "historical_break_evidence": "NOT_ESTABLISHED",
        "latest_daily_close": daily_bars[-1].close if daily_bars else None,
        "weekly_close": weekly_close,
        "evaluation_date": evaluation_date,
        "weekly_bar_date": weekly_bar_date,
        "trigger_timeframe": trigger_timeframe,
        "trigger_dates": trigger_dates,
        "current_recovery": current_recovery,
        "recovery_basis": "CURRENT_LINE_COMPARISON_NOT_HISTORICAL_BREAK",
        "observed_support_reclaim": observed_reclaim,
        "current_position": ("ABOVE_SUPPORT" if current_price > float(support["zone_high"]) else
                             "INSIDE_SUPPORT" if current_price >= float(support["zone_low"]) else
                             "ABOVE_INVALIDATION" if current_price > invalidation else "AT_OR_BELOW_INVALIDATION"),
        "chart_only": True,
    }


def calculate_risk_reward(
    *,
    current_price: float,
    resistance: Mapping[str, object] | None,
    invalidation: Mapping[str, object],
    support: Mapping[str, object] | None = None,
) -> dict[str, object]:
    if resistance is None:
        return {"available": False, "reason": "resistance_unavailable"}
    if invalidation.get("available") is not True:
        return {
            "available": False,
            "reason": "invalidation_unavailable",
            "blocking_reason": invalidation.get("reason"),
        }
    target = float(resistance["zone_low"])
    if support is not None:
        support_low = float(support["zone_low"])
        support_high = float(support["zone_high"])
        resistance_high = float(resistance["zone_high"])
        if target <= support_high and resistance_high >= support_low:
            return {
                "available": False,
                "reason": "nearest_support_resistance_overlap",
                "support_zone_low": _round(support_low),
                "support_zone_high": _round(support_high),
                "resistance_zone_low": _round(target),
                "resistance_zone_high": _round(resistance_high),
            }
    invalidation_price = float(invalidation["price"])

    def scenario(entry: float, label: str) -> dict[str, object] | None:
        upside = target - entry
        downside = entry - invalidation_price
        if upside <= 0 or downside <= 0:
            return None
        ratio = upside / downside
        return {
            "scenario": label,
            "entry": _round(entry),
            "target": _round(target),
            "target_basis": "nearest_strong_or_medium_resistance_lower_bound",
            "invalidation": _round(invalidation_price),
            "upside": _round(upside),
            "downside": _round(downside),
            "ratio": _round(ratio),
            "classification": "attractive" if ratio >= 2 else "conditional" if ratio >= 1 else "poor_chase",
        }

    current = scenario(current_price, "current_price")
    support_entry = None
    if support is not None:
        midpoint = (float(support["zone_low"]) + float(support["zone_high"])) / 2
        support_entry = scenario(midpoint, "support_midpoint_not_order_price")
    if current is None and support_entry is None:
        return {"available": False, "reason": "non_positive_upside_or_downside"}
    return {
        "available": True,
        "current_price": current,
        "support_entry": support_entry,
        "nearest_target_enforced": True,
    }


def select_nearest_meaningful_zones(
    classified_zones: Mapping[str, Sequence[Mapping[str, object]]],
) -> tuple[Mapping[str, object] | None, Mapping[str, object] | None]:
    supports = [
        zone
        for zone in [
            *classified_zones.get("active", []),
            *classified_zones.get("support", []),
        ]
        if zone.get("strength") in {"Strong", "Medium"}
    ]
    resistances = [
        zone
        for zone in classified_zones.get("resistance", [])
        if zone.get("strength") in {"Strong", "Medium"}
    ]
    return (
        supports[0] if supports else None,
        resistances[0] if resistances else None,
    )


def _anchor_keys(zone):
    if zone.get("anchor_keys"):
        return tuple(sorted(set(zone["anchor_keys"])))
    kind = zone.get("pivot_type")
    if kind not in ("low", "high"):
        return ()
    return tuple(sorted({f'{zone["timeframe"]}:{day}:{kind}' for day in zone.get("pivot_dates", ())}))


def _entry_role(zone, bars, price):
    """Original confirmed role, or a reversal observed after its confirmation.

    Position alone does not prove that a former support became resistance.
    An unresolved transition remains context, never a firm RR target.
    """
    original = set(zone.get("anchor_roles") or (
        ["support"] if zone.get("pivot_type") == "low" else
        ["resistance"] if zone.get("pivot_type") == "high" else []))
    lo, hi = float(zone["zone_low"]), float(zone["zone_high"])
    if original == {"support"} and price >= lo:
        return "support", "ORIGINAL_SUPPORT"
    if original == {"resistance"} and price <= hi:
        return "resistance", "ORIGINAL_RESISTANCE"
    confirmed = zone.get("confirmation_bar")
    if not confirmed:
        return "unresolved", "ROLE_TRANSITION_UNCONFIRMED"
    # Use only observed completed bars of the source frame. A close on the
    # other side plus a later test from that side is a real role observation,
    # not a claim about a prior dynamically calculated invalidation.
    above = below = False
    support_test = resistance_test = None
    for bar in bars:
        if bar.date <= confirmed:
            continue
        if above and bar.low <= hi and bar.close > hi:
            support_test = bar.date
        if below and bar.high >= lo and bar.close < lo:
            resistance_test = bar.date
        if bar.close > hi:
            above = True
            below = False
            resistance_test = None
        elif bar.close < lo:
            below = True
            above = False
            support_test = None
    if price >= lo and support_test:
        return "support", "OBSERVED_RETEST:" + support_test
    if price <= hi and resistance_test:
        return "resistance", "OBSERVED_RETEST:" + resistance_test
    return "unresolved", "ROLE_TRANSITION_UNCONFIRMED"


def _candidate_scenario(zone, all_zones, price, resistance, invalid, current_rr):
    """Current and hypothetical support-entry scenarios have separate targets."""
    lo, hi = zone["zone_low"], zone["zone_high"]
    def identity(z):
        keys = _anchor_keys(z)
        return (z["timeframe"], keys or (z.get("pivot_type"), z["zone_low"], z["zone_high"]))
    def role(z):
        return z.get("entry_role") or _entry_role(z, (), price)[0]
    others = [z for z in all_zones if (z.get("strength") in ("Strong", "Medium")
              or z.get("source") == "price_structure_wave_fibonacci_v3")
              and identity(z) != identity(zone)]
    actual_resistance = [z for z in others if role(z) == "resistance"]
    target = min((z for z in actual_resistance if z["zone_low"] > price),
                 key=lambda z: z["zone_low"], default=None)
    # Compatibility for callers supplying a resistance outside all_zones.
    if resistance is not None and role(resistance) == "resistance" and resistance["zone_low"] > price:
        if target is None or resistance["zone_low"] < target["zone_low"]:
            target = resistance
    active = any(z["zone_low"] <= price <= z["zone_high"] for z in actual_resistance)
    band_overlap = min((z for z in actual_resistance if z["zone_low"] <= hi and z["zone_high"] >= lo),
                       key=lambda z: max(lo, z["zone_low"]), default=None)
    overlap = band_overlap is not None
    # A prior confirmed resistance below the current quote is a legitimate
    # *hypothetical* re-approach barrier. A different support below the quote
    # is not automatically resistance when a future lower entry is imagined.
    band_pool = [z for z in others if z["zone_low"] > hi and
                 (role(z) == "resistance" or z.get("anchor_roles") == ["resistance"]
                  or z.get("pivot_type") == "high")]
    if target is not None and target["zone_low"] > hi:
        band_pool.append(target)
    band = min(band_pool, key=lambda z: z["zone_low"], default=None)
    possible = [z for z in others if role(z) != "resistance" and z["zone_low"] > hi
                and (z["zone_low"] <= price or role(z) == "unresolved")]
    # Unresolved intervening role affects only the hypothetical band. Do not
    # skip it to manufacture a distant fixed target.
    band_blocker = band_overlap or min(
        (z for z in possible if z["zone_low"] < (band["zone_low"] if band else math.inf)
         and z not in band_pool), key=lambda z: z["zone_low"], default=None)
    band_reason = ("SUPPORT_RESISTANCE_OVERLAP" if overlap else
                   "INTERMEDIATE_ROLE_UNCONFIRMED" if band_blocker is not None else
                   "RESISTANCE_UNAVAILABLE" if band is None else None)
    if band_reason:
        band = None
    stop = _number(invalid.get("price"))
    current = (calculate_risk_reward(current_price=price, resistance=target,
                invalidation=invalid, support=None)
               if target is not None and not active and stop is not None and 0 < stop < price else {})
    rr = current.get("current_price") or {}
    # The existing RR calculator's availability flag remains authoritative.
    band_rr = {}
    if band is not None and stop is not None and 0 < stop < lo:
        band_rr = (calculate_risk_reward(current_price=(lo + hi) / 2,
                   resistance=band, invalidation=invalid, support=None).get("current_price") or {})
    unknown_above = min((z for z in others if role(z) == "unresolved"
                         and z["zone_high"] >= price and
                         (target is None or z["zone_low"] < target["zone_low"])),
                        key=lambda z: z["zone_low"], default=None)
    def target_meta(z, *, bounds=False):
        if z is None:
            return None
        return dict(source=z.get("source", "deterministic_ohlcv_structure"),
                    zone_id=z.get("zone_id"), timeframe=z["timeframe"],
                    role_basis=z.get("entry_role_basis", role(z)),
                    anchor_refs=list(z.get("price_anchor_refs") or _anchor_keys(z)),
                    **({"zone_low": z["zone_low"], "zone_high": z["zone_high"]} if bounds else {}))
    return {k: v for k, v in {
        "reference_price": price, "invalidation": stop,
        "invalidation_reason": invalid.get("reason"), "status": invalid.get("status"),
        "current_recovery": invalid.get("current_recovery"),
        "recovery_basis": invalid.get("recovery_basis"),
        "observed_support_reclaim": invalid.get("observed_support_reclaim"),
        "current_position": invalid.get("current_position"),
        "confirmation_bar": zone.get("confirmation_bar"), "weekly_bar_date": invalid.get("weekly_bar_date"),
        "current_target": target["zone_low"] if target else None,
        "current_target_basis": target_meta(target),
        "current_rr": rr.get("ratio"), "classification": rr.get("classification"),
        "current_rr_reason": ("ACTIVE_RESISTANCE_OVERLAP" if active else
                              "RESISTANCE_UNAVAILABLE" if not target else
                              "INVALIDATION_UNAVAILABLE" if stop is None or stop <= 0 else
                              "PRICE_AT_OR_BELOW_INVALIDATION" if price <= stop else
                              current.get("reason") if not rr else None),
        "current_upside_pct": _round((target["zone_low"] - price) / price * 100) if rr else None,
        "current_downside_pct": _round((price - stop) / price * 100) if rr else None,
        "possible_current_barrier": unknown_above["zone_low"] if unknown_above else None,
        "possible_current_barrier_basis": target_meta(unknown_above, bounds=True),
        "band_blocker_basis": ("SAME_AS_CURRENT_BARRIER" if band_blocker is not None and band_blocker is unknown_above
                               else target_meta(band_blocker, bounds=True)),
        "band_target": band["zone_low"] if band else None,
        "band_target_basis": ("SAME_AS_CURRENT" if band is not None and band is target
                              else target_meta(band)),
        "band_target_assumption": "HYPOTHETICAL_REAPPROACH" if band and role(band) != "resistance" else None,
        "band_rr": band_rr.get("ratio"), "band_reason": band_reason,
        "band_overlap": overlap, "active_obstacle": active, "current_overlap": active,
        "chart_only": True,
    }.items() if v is not None}


def project_entry_scenarios(structure, *, periods, timeframes, quote, session, v3_proposals=(),
                            observation_sources=None):
    """Use the existing scheduled Source, original zones and I/RR functions.

    This changes only the tactical candidate projection, not the original
    structural score or global chart state. Current-price ownership is never
    obtained from V3. Distinct price anchors retain their own price bands.
    """
    from app.services.entry_price_basis import frame_matches_price
    from app.services.new_buyer_base_contract import number
    price = number(quote.get("value"))
    if price is None or price <= 0 or not frame_matches_price(
            dict(timeframes.get("daily", {}), currency=quote.get("currency")),
            timeframe="daily", frame_as_of=timeframes.get("daily", {}).get("as_of_date"),
            price=quote, session=session):
        return structure
    price = float(price)
    frames = {tf for tf, frame in timeframes.items() if frame_matches_price(
        dict(frame, currency=quote.get("currency")), timeframe=tf,
        frame_as_of=frame.get("as_of_date"), price=quote, session=session)}
    bars = {tf: normalize_structure_bars(periods.get(tf, [])) for tf in frames}
    original = [dict(z) for z in structure.get("all_zones", ())
                if z.get("strength") in ("Strong", "Medium") and z.get("timeframe") in frames]
    pool = []
    by_anchors = {}
    for zone in (*original, *v3_proposals):
        if zone.get("timeframe") not in frames:
            continue
        z = dict(zone)
        if not 0 < z["zone_low"] <= z["zone_high"]:
            continue
        keys = _anchor_keys(z)
        z["entry_role"], z["entry_role_basis"] = _entry_role(z, bars[z["timeframe"]], price)
        key = keys
        if keys and key in by_anchors:
            existing = by_anchors[key]
            # Keep one original band for the same anchors/role. For resistance,
            # prefer the actual nearer lower edge; never enlarge the target.
            if ((existing["entry_role"] == "unresolved" and z["entry_role"] != "unresolved")
                    or (z["entry_role"] == existing["entry_role"] == "resistance"
                        and z["zone_low"] < existing["zone_low"])):
                pool[pool.index(existing)] = z
                by_anchors[key] = z
                existing, z = z, existing
            related = set(existing.get("related_zone_ids", ())) | set(z.get("related_zone_ids", ()))
            if z.get("zone_id"):
                related.add(z["zone_id"])
            if related:
                existing["related_zone_ids"] = sorted(related)
            anchors = sorted(set(existing.get("price_anchor_refs", ())) | set(z.get("price_anchor_refs", ())))
            if anchors:
                existing["price_anchor_refs"] = anchors
            # Alternative bounds do not transfer their Fib/other contributors
            # to the retained band's exact provenance.
            if (existing["zone_low"], existing["zone_high"]) == (z["zone_low"], z["zone_high"]):
                refs = sorted(set(existing.get("source_refs", ())) | set(z.get("source_refs", ())))
                if refs:
                    existing["source_refs"] = refs
            continue
        pool.append(z)
        if keys:
            by_anchors[key] = z
    supports = [z for z in pool if z["entry_role"] == "support"]
    resistances = sorted((z for z in pool if z["entry_role"] == "resistance"
                          and z["zone_low"] > price), key=lambda z: z["zone_low"])
    target = resistances[0] if resistances else None
    def distance(z):
        return max(price - z["zone_high"], 0)
    # Preserve the existing two legacy candidates and add the original
    # per-frame nearest/major V3 choices, not the user's display top four.
    legacy = sorted((z for z in supports if z.get("source") != "price_structure_wave_fibonacci_v3"),
                    key=distance)[:2]
    choices = list(legacy)
    for tf in ("daily", "weekly", "monthly"):
        local = [z for z in supports if z.get("source") == "price_structure_wave_fibonacci_v3"
                 and z["timeframe"] == tf]
        if local:
            for z in (min(local, key=distance),
                      max(local, key=lambda x: (x.get("structural_importance", 0),
                          x.get("confirmation_quality", 0), -distance(x)))):
                if z not in choices:
                    choices.append(z)
    atr = structure.get("atr", {})
    daily = bars.get("daily", [])
    weekly = bars.get("weekly", [])
    ratio = _number(timeframes.get("daily", {}).get("volume_ratio_20"))
    supply = structure.get("supply_classification", {}).get("classification", "unavailable")
    for zone in choices:
        inv = calculate_invalidation(zone, current_price=price,
            daily_atr=_number(atr.get("daily", {}).get("value")),
            weekly_atr=_number(atr.get("weekly", {}).get("value")),
            daily_bars=daily, weekly_bars=weekly, volume_ratio=ratio,
            supply_classification=supply)
        zone["entry_scenario"] = _candidate_scenario(zone, pool, price, target, inv, {})
    if observation_sources is not None:
        # Retain the pre-slice sources, never raise their eligibility.
        observation_sources.update(frames=sorted(frames), session=session, quote=dict(quote),
            zones=[dict(frame=z["timeframe"], low=z["zone_low"], high=z["zone_high"],
                        role=z["entry_role"], basis=z["entry_role_basis"],
                        anchors=list(_anchor_keys(z)), source=z.get("source", "legacy"),
                        refs=z.get("price_anchor_refs", []), known=z.get("confirmation_bar"))
                   for z in pool if _anchor_keys(z) and z.get("confirmation_bar")])
    result = dict(structure, entry_supports=choices, entry_resistances=resistances[:1])
    result.setdefault("as_of_date", session)
    result.setdefault("price_basis", quote["basis"])
    return result


def determine_chart_state(
    *,
    current_price: float,
    classified_zones: Mapping[str, Sequence[Mapping[str, object]]],
    all_zones: Sequence[Mapping[str, object]],
    invalidation: Mapping[str, object],
    risk_reward: Mapping[str, object],
    daily_bars: Sequence[StructureBar],
    volume_ratio: float | None,
    upper_wick_pct: float | None,
    close_location_pct: float | None,
    supply: Mapping[str, object],
    bollinger_values: Mapping[str, float],
    fibonacci_sets: Mapping[str, Mapping[str, object]],
    major_swing_count: int,
) -> dict[str, object]:
    supply_classification = str(supply.get("classification") or "unavailable")
    blockers: list[str] = []
    if supply_classification == "unavailable":
        blockers.append("verified_supply_unavailable")
    invalid_status = str(invalidation.get("status") or "unavailable")
    if invalid_status in {"hard_invalid", "accelerated_invalid"}:
        return {
            "state": "INVALID",
            "confidence": "high",
            "reasons": [invalid_status],
            "blocking_unknowns": blockers,
            "user_semantics": "price_scenario_reassessment",
        }
    if invalid_status in {"higher_timeframe_review", "lower_timeframe_review", "recovered_review"}:
        return {
            "state": "WAIT",
            "confidence": "medium",
            "reasons": [invalid_status],
            "blocking_unknowns": blockers,
            "user_semantics": "price_structure_wait_not_sell_command",
        }
    if risk_reward.get("reason") == "nearest_support_resistance_overlap":
        return {
            "state": "WAIT",
            "confidence": "medium",
            "reasons": ["support_resistance_overlap"],
            "blocking_unknowns": blockers,
            "user_semantics": "price_structure_wait_not_sell_command",
        }

    extension_levels = [
        float(value)
        for fib in fibonacci_sets.values()
        for key, value in dict(fib.get("extensions") or {}).items()
        if key in {"1.618", "2.618"}
    ]
    long_resistance = [
        float(zone["zone_low"])
        for zone in classified_zones.get("resistance", [])
        if zone.get("strength") == "Strong" and zone.get("timeframe") in {"weekly", "monthly"}
    ]
    trim_levels = [
        *long_resistance,
        *(value for key, value in bollinger_values.items() if key in {"24_month", "54_month"}),
        *extension_levels,
    ]
    near_trim_level = any(
        level > 0 and abs(current_price - level) / current_price <= 0.02 for level in trim_levels
    )
    trim_signals = sum(
        (
            volume_ratio is not None and volume_ratio >= 1.5,
            upper_wick_pct is not None and upper_wick_pct >= 35,
            close_location_pct is not None and close_location_pct <= 55,
            supply_classification == "distribution",
        )
    )
    if near_trim_level and trim_signals >= 2:
        return {
            "state": "TRIM",
            "confidence": "medium" if blockers else "high",
            "reasons": ["near_long_term_reference", f"exhaustion_signals:{trim_signals}"],
            "blocking_unknowns": blockers,
            "user_semantics": "holder_position_management",
        }

    crossed = [
        zone
        for zone in all_zones
        if zone.get("pivot_type") == "high"
        and zone.get("strength") in {"Strong", "Medium"}
        and float(zone["zone_high"]) < current_price
        and len(daily_bars) >= 2
        and daily_bars[-1].close > float(zone["zone_high"])
        and daily_bars[-2].close > float(zone["zone_high"])
    ]
    crossed.sort(key=lambda zone: current_price - float(zone["zone_high"]))
    if crossed and volume_ratio is not None and volume_ratio >= 1.2:
        confidence = (
            "high"
            if supply_classification == "strong_joint"
            else "medium"
            if supply_classification in {"foreign_led", "institution_led"}
            else "low"
        )
        if supply_classification == "unavailable":
            blockers.append("supply_dependent_confirmation_limited")
        blockers.append("trading_value_ratio_unavailable")
        return {
            "state": "CONFIRM_ENTRY",
            "confidence": confidence,
            "reasons": ["two_close_breakout", "volume_ratio_confirmed"],
            "blocking_unknowns": list(dict.fromkeys(blockers)),
            "breakout_zone": dict(crossed[0]),
            "user_semantics": "confirmed_breakout_not_buy_command",
        }

    active_supports = [
        zone
        for zone in classified_zones.get("active", [])
        if zone.get("pivot_type") == "low" and zone.get("strength") in {"Strong", "Medium"}
    ]
    scenario_rr = risk_reward.get("support_entry")
    ratio = float(scenario_rr.get("ratio")) if isinstance(scenario_rr, dict) else None
    acceptable_volume = volume_ratio is not None and 0.8 <= volume_ratio <= 1.1
    not_distribution = supply_classification != "distribution"
    if active_supports and acceptable_volume and not_distribution and ratio is not None:
        rank = int(active_supports[0].get("support_rank") or 1)
        if rank >= 2 and ratio >= 2:
            return {
                "state": "SECOND_SUPPORT_ENTRY",
                "confidence": "medium" if blockers else "high",
                "reasons": ["inside_second_support", "quiet_volume", "rr_at_least_2"],
                "blocking_unknowns": blockers,
                "user_semantics": "second_support_scenario_not_order",
            }
        if ratio >= 1.5:
            return {
                "state": "SUPPORT_ENTRY",
                "confidence": "medium" if blockers or ratio < 2 else "high",
                "reasons": ["inside_primary_support", "quiet_volume", "rr_at_least_1_5"],
                "blocking_unknowns": blockers,
                "user_semantics": "support_scenario_not_order",
            }

    nearest_resistance = next(
        (
            zone
            for zone in classified_zones.get("resistance", [])
            if zone.get("strength") in {"Strong", "Medium"}
        ),
        None,
    )
    current_rr = risk_reward.get("current_price")
    current_ratio = float(current_rr.get("ratio")) if isinstance(current_rr, dict) else None
    wait_reasons: list[str] = []
    if current_ratio is not None and current_ratio < 1.5:
        wait_reasons.append("rr_below_1_5")
    if nearest_resistance is not None and float(nearest_resistance["distance_pct"]) <= 2:
        wait_reasons.append("strong_or_medium_resistance_within_2pct")
    if supply_classification == "distribution":
        wait_reasons.append("distribution")
    if wait_reasons:
        return {
            "state": "WAIT",
            "confidence": "medium",
            "reasons": wait_reasons,
            "blocking_unknowns": blockers,
            "user_semantics": "price_structure_wait_not_sell_command",
        }

    support_exists = any(
        zone.get("strength") in {"Strong", "Medium"}
        for zone in [
            *classified_zones.get("support", []),
            *classified_zones.get("active", []),
        ]
    )
    if major_swing_count >= 3 and support_exists and invalid_status == "intact":
        return {
            "state": "HOLD",
            "confidence": "medium" if blockers else "high",
            "reasons": ["major_structure_and_support_intact"],
            "blocking_unknowns": blockers,
            "user_semantics": "holder_structure_not_new_entry",
        }
    return {
        "state": "WAIT",
        "confidence": "low" if blockers else "medium",
        "reasons": ["support_or_breakout_setup_absent"],
        "blocking_unknowns": blockers,
        "user_semantics": "insufficient_setup",
    }


def analyze_chart_structure(
    raw_by_timeframe: Mapping[str, Sequence[Mapping[str, object]]],
    *,
    timeframe_contexts: Mapping[str, Mapping[str, object]] | None = None,
    investor_supply: InvestorSupplyContext | Mapping[str, object] | None = None,
    price_basis: str = "adjusted_close",
    provider_native: bool = False,
    defer_entry_scenarios: bool = False,
    observation_sources: dict | None = None,
) -> dict[str, object]:
    timeframe_contexts = timeframe_contexts or {}
    series_by_timeframe = {
        timeframe: normalize_bar_series(
            raw_by_timeframe.get(timeframe, []),
            timeframe,  # type: ignore[arg-type]
            lookback=MAJOR_CONFIG[timeframe].lookback,  # type: ignore[index]
            price_basis=price_basis,
        )
        for timeframe in ("daily", "weekly", "monthly")
    }
    bars_by_timeframe = {
        timeframe: list(series.bars)
        for timeframe, series in series_by_timeframe.items()
    }
    atr_series = {
        timeframe: calc_wilder_atr(bars)
        for timeframe, bars in bars_by_timeframe.items()
    }
    atr_output = {
        timeframe: {
            "available": bool(values and values[-1] is not None),
            "period": 14,
            "method": "wilder_recursive",
            "value": _round(values[-1]) if values else None,
            "source": "deterministic_engine",
        }
        for timeframe, values in atr_series.items()
    }
    local_pivots = {
        timeframe: detect_local_pivots(raw_by_timeframe.get(timeframe, []), timeframe)  # type: ignore[arg-type]
        for timeframe in ("daily", "weekly", "monthly")
    }
    # Optional projection for fresh analysis only. Leave the original zones,
    # scoring, chart facts and baseline replay byte-identical.
    if observation_sources is not None and provider_native:
        observation_sources["pivots"] = {
            tf: [dict(day=p.date, price=p.price, kind=p.kind, confirmed=p.confirmation_bar)
                 for p in values if p.validated and p.confirmation_bar]
            for tf, values in local_pivots.items()}
    raw_zones = {
        timeframe: build_price_zones(
            local_pivots[timeframe],  # type: ignore[index]
            timeframe,  # type: ignore[arg-type]
            # Pivot indexes and recency must share the normalized local window,
            # which can differ from the major-swing window (weekly: 120 vs 156).
            bar_count=len(
                normalize_structure_bars(
                    raw_by_timeframe.get(timeframe, []),
                    lookback=LOCAL_PIVOT_LOOKBACKS[timeframe],  # type: ignore[index]
                )
            ),
        )
        for timeframe in ("daily", "weekly", "monthly")
    }
    major_swings_by_timeframe = {
        timeframe: detect_major_swings_from_normalized_bars(
            series_by_timeframe[timeframe]
        )
        for timeframe in ("daily", "weekly", "monthly")
    }
    primary_timeframe: Timeframe = (
        "weekly" if len(bars_by_timeframe["weekly"]) >= 60 else "daily"
    )
    primary_swings = major_swings_by_timeframe[primary_timeframe]
    anchors = select_major_anchors(
        primary_swings,
        series_by_timeframe[primary_timeframe],
    )
    elliott = build_tentative_elliott_count(primary_swings, anchors)
    anchor_alignment = validate_anchor_alignment(
        anchors,
        series_by_timeframe[primary_timeframe],
    )
    fibonacci = calculate_fibonacci_sets(
        anchors,
        series_by_timeframe[primary_timeframe],
    )
    fibonacci_status = {
        "available": bool(fibonacci),
        "reason": (
            anchor_alignment.get("reason")
            if anchor_alignment.get("valid") is not True
            else None if fibonacci else "eligible_anchor_pair_unavailable"
        ),
        "anchor_alignment": anchor_alignment,
    }
    fib_retracements = [
        float(value)
        for item in fibonacci.values()
        if item.get("usable_as_context") is True
        for key, value in dict(item.get("retracements") or {}).items()
        if key in {"0.382", "0.5", "0.618"}
    ]
    daily_context = dict(timeframe_contexts.get("daily") or {})
    bollinger_values = {
        key: float(value)
        for key, value in dict(daily_context.get("bollinger_upper") or {}).items()
        if _number(value) is not None
    }
    if provider_native:
        # Provider BB periods/std conventions are not the legacy confluence contract.
        bollinger_values = {}
    all_zones = score_price_zones(
        raw_zones,
        bollinger_values=list(bollinger_values.values()),
        fibonacci_values=fib_retracements,
    )
    daily_bars = bars_by_timeframe["daily"]
    current_price = daily_bars[-1].close if daily_bars else None
    classified = (
        classify_price_zones(all_zones, current_price)
        if current_price is not None
        else {"support": [], "resistance": [], "active": []}
    )
    boxes = {
        timeframe: detect_boxes(
            raw_by_timeframe.get(timeframe, []),
            raw_zones[timeframe],
            timeframe,  # type: ignore[arg-type]
        )
        for timeframe in ("daily", "weekly", "monthly")
    }
    support, resistance = select_nearest_meaningful_zones(classified)
    supply = classify_supply_context(investor_supply)
    volume_ratio = _number(daily_context.get("volume_ratio_20"))
    daily_candle = dict(daily_context.get("candle") or {})
    invalidation = (
        calculate_invalidation(
            support,
            current_price=current_price,
            daily_atr=_number(atr_output["daily"].get("value")),
            weekly_atr=_number(atr_output["weekly"].get("value")),
            daily_bars=daily_bars,
            weekly_bars=bars_by_timeframe["weekly"],
            volume_ratio=volume_ratio,
            supply_classification=str(supply["classification"]),
        )
        if current_price is not None
        else {"available": False, "reason": "current_price_unavailable"}
    )
    risk_reward = (
        calculate_risk_reward(
            current_price=current_price,
            resistance=resistance,
            invalidation=invalidation,
            support=support,
        )
        if current_price is not None
        else {"available": False, "reason": "current_price_unavailable"}
    )
    choices = [] if defer_entry_scenarios else [z for z in (*classified["active"], *classified["support"])
               if z["strength"] in {"Strong", "Medium"}][:2]
    for zone in choices:
        inv, rr = invalidation, risk_reward
        if zone is not support:
            inv = calculate_invalidation(zone, current_price=current_price,
                daily_atr=_number(atr_output["daily"].get("value")), weekly_atr=_number(atr_output["weekly"].get("value")),
                daily_bars=daily_bars, weekly_bars=bars_by_timeframe["weekly"], volume_ratio=volume_ratio,
                supply_classification=str(supply["classification"]))
            rr = calculate_risk_reward(current_price=current_price, resistance=resistance, invalidation=inv, support=zone)
        zone["entry_scenario"] = _candidate_scenario(zone, all_zones, current_price, resistance, inv, rr)
    chart_state = (
        determine_chart_state(
            current_price=current_price,
            classified_zones=classified,
            all_zones=all_zones,
            invalidation=invalidation,
            risk_reward=risk_reward,
            daily_bars=daily_bars,
            volume_ratio=volume_ratio,
            upper_wick_pct=_number(daily_candle.get("upper_wick_pct")),
            close_location_pct=_number(daily_candle.get("close_location_pct")),
            supply=supply,
            bollinger_values=bollinger_values,
            fibonacci_sets=fibonacci,
            major_swing_count=len(primary_swings),
        )
        if current_price is not None
        else {
            "state": "WAIT",
            "confidence": "low",
            "reasons": ["current_price_unavailable"],
            "blocking_unknowns": [],
        }
    )
    as_of_date = daily_bars[-1].date if daily_bars else None
    unavailable: list[str] = []
    availability = {
        "atr": any(item["available"] for item in atr_output.values()),
        "local_pivots": any(local_pivots.values()),
        "support_resistance": bool(all_zones),
        "box_ranges": any(boxes.values()),
        "major_swings": bool(primary_swings),
        "elliott_wave": bool(elliott.get("available")),
        "fibonacci": bool(fibonacci),
        "risk_reward": bool(risk_reward.get("available")),
        "invalidation": bool(invalidation.get("available")),
        "chart_state_machine": current_price is not None,
    }
    unavailable.extend(key for key, value in availability.items() if not value)
    return {
        "algorithm_version": ALGORITHM_VERSION,
        "source": "thesis_monitor_deterministic_ohlcv_structure",
        "as_of_date": as_of_date,
        "price_basis": price_basis,
        "availability": availability,
        "unavailable_fields": unavailable,
        "atr": atr_output,
        "local_pivots": {
            timeframe: [asdict(pivot) for pivot in pivots]
            for timeframe, pivots in local_pivots.items()
        },
        "zones": classified,
        "all_zones": all_zones,
        "boxes": boxes,
        "major_swings": {
            "primary_timeframe": primary_timeframe,
            "fallback_used": primary_timeframe == "daily",
            "canonical_series": {
                "lookback_start_date": series_by_timeframe[
                    primary_timeframe
                ].lookback_start_date,
                "lookback_end_date": series_by_timeframe[
                    primary_timeframe
                ].lookback_end_date,
                "source_count": series_by_timeframe[primary_timeframe].source_count,
                "actual_count": series_by_timeframe[primary_timeframe].actual_count,
                "price_basis": series_by_timeframe[primary_timeframe].price_basis,
            },
            "points": [_swing_dict(swing) for swing in primary_swings],
            "by_timeframe": {
                timeframe: [_swing_dict(swing) for swing in swings]
                for timeframe, swings in major_swings_by_timeframe.items()
            },
        },
        "major_anchors": anchors,
        "elliott": elliott,
        "fibonacci": fibonacci,
        "fibonacci_status": fibonacci_status,
        "invalidation": invalidation,
        "risk_reward": risk_reward,
        "supply_classification": supply,
        "chart_state": chart_state,
    }
