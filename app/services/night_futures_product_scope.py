"""Product scope shared by acquisition, replay, consumption, and display."""

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class NightProduct:
    fact_id: str
    name: str
    master_kind: str
    master_underlying: str
    kis_code_prefix: str
    isin_prefix: str
    tick: Decimal


CONTRACT = "configured-night-product-scope-v1"
PRODUCT_METADATA = {
    "KOSPI200": NightProduct("market:night_futures:1", "코스피200", "1", "2001", "A01", "KR4A01", Decimal("0.05")),
    "KOSDAQ150": NightProduct("market:night_futures:2", "코스닥150", "3", "3003", "A06", "KR4A06", Decimal("0.1")),
}
PRODUCTS = tuple(PRODUCT_METADATA)
SERIES_CODES = {product: f"KRX_{product}_NIGHT_FUT" for product in PRODUCTS}
SERIES = tuple(SERIES_CODES.values())
LABELS = {series: f"{product} 최근월물" for product, series in SERIES_CODES.items()}
FACT_IDS = {SERIES_CODES[product]: metadata.fact_id for product, metadata in PRODUCT_METADATA.items()}


def complete_series(observations):
    values = [getattr(row, "series_code", None) for row in observations]
    return len(values) == len(SERIES) and set(values) == set(SERIES)


def scope_receipt():
    return {"contract": CONTRACT, "products": list(PRODUCTS), "series": list(SERIES)}
