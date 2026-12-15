"""Display-only differences between two existing, verified regular snapshots."""

from math import isfinite

from app.services.technical_observations import UP


def _read(source, ticker, security, day, market, current):
    raw = (source.get("stocks") or {}).get(ticker) or {}
    stock = raw["packet"]["stocks"][0]
    view = stock["technical_context"]["native_view"]
    period = view["periods"]["daily"]
    if (
        raw["preopen_source"]["security"]["canonical_security_id"] != security
        or raw["ticker"] != ticker
        or stock["ticker"] != ticker
        or view["market"] != market
        or raw["fresh_run_id"] != source["source_generation_id"]
        or view["allowed_use"] != "MONITORING_TECHNICAL"
        or view["adjusted"] is not True
        or stock["technical_context"]["quality"]["D"]["usable_for_current_reasoning"] is not True
        or not stock["chart_context"]["available"]
        or period["status"] != "AVAILABLE"
        or period["completed_as_of"] != current
        or view["cutoff"] != current
    ):
        return None
    matches = [r for r in period["rows"] if r["date"] == day]
    if len(matches) != 1 or matches[0].get("bar_state") != "COMPLETE":
        return None
    row = matches[0]
    if not all(type(row[k]) in (float, int) and isfinite(row[k]) for k in ("close", "volume")):
        return None
    return (view["provider"], view["provider_code"], view["indicator_schema"]), row, period


def changed_observation(previous, current, stock, day, completed, market):
    """Never infer which vintage is final, nor use a second vintage in an event."""
    try:
        ticker, security = stock["ticker"], stock["security_id"]
        a = _read(previous, ticker, security, day, market, day)
        b = _read(current, ticker, security, day, market, completed)
        if not a or not b or a[0] != b[0] or not day < completed:
            return None
        old, new = a[1], b[1]
        if old["close"] == new["close"] and old["volume"] == new["volume"]:
            return None
        signals = []
        for key, label in (
            (UP, "볼린저 상단"),
            (UP.replace("UPPER", "LOWER"), "볼린저 하단"),
            ("VOLUME_RATIO_20", "거래량 평균"),
        ):
            if any(p[2]["indicator_quality"].get(key) != "PROVIDER_NATIVE" for p in (a, b)):
                continue
            v = [r["indicators"].get(key) for r in (old, new)]
            if not all(type(n) in (float, int) and isfinite(n) for n in v):
                continue
            above = [
                n >= 1 if key == "VOLUME_RATIO_20" else r["close"] >= n
                for r, n in zip((old, new), v)
            ]
            if above[0] != above[1]:
                signals.append(label + (" 하회→이상" if above[1] else " 이상→하회"))
        return dict(
            day=day,
            prior_close=old["close"],
            later_close=new["close"],
            prior_volume=old["volume"],
            later_volume=new["volume"],
            changes=signals,
            prior_source=a[2]["source_hash"],
            later_source=b[2]["source_hash"],
        )
    except (TypeError, ValueError, KeyError, IndexError, AttributeError, OverflowError):
        return None


def difference_line(name, item):
    fields = []
    for key, label in (("close", "조정 종가"), ("volume", "거래량")):
        a, b = item["prior_" + key], item["later_" + key]
        if a != b:
            fields.append(f"{label} {a:,} → {b:,}")
    return name + " · " + " / ".join([*fields, *item["changes"]])
