from datetime import datetime, timezone
from math import isfinite
from collections.abc import Callable

import httpx

from app.config import get_settings
from app.macro.providers.base import CollectedObservation, MacroProviderResult
from app.services.macro_source_time import publication_context, observed_timestamp


KEY_STAT_FILTERS = {
    "한국은행 기준금리": ("BOK_BASE_RATE", "rates"),
    "국고채수익률(3년)": ("KR_GOVT_3Y", "rates"),
    "국고채수익률(5년)": ("KR_GOVT_5Y", "rates"),
    "회사채수익률(3년,AA-)": ("KR_CORP_3Y_AA_MINUS", "rates"),
    "원/달러 환율": ("USDKRW", "fx"),
    "소비자물가지수": ("KR_CPI", "inflation"),
    "M2": ("KR_M2", "liquidity"),
}

KEY_STAT_NAMES = {
    "BOK_BASE_RATE": {"한국은행 기준금리"},
    "KR_GOVT_3Y": {"국고채수익률(3년)"},
    "KR_GOVT_5Y": {"국고채수익률(5년)"},
    "KR_CORP_3Y_AA_MINUS": {"회사채수익률(3년,AA-)"},
    "USDKRW": {"원/달러 환율(종가)", "원/달러 환율"},
    "KR_CPI": {"소비자물가지수"},
    "KR_M2": {"M2", "M2(광의통화, 평잔)"},
}


class EcosProvider:
    name = "ecos"

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None, *,
                 clock: Callable[[], datetime] | None = None, daily_fx=(), settings=None, event_hooks=None) -> None:
        self.settings = settings if settings is not None else get_settings()
        self.transport = transport
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.daily_fx = tuple(daily_fx)
        self.event_hooks = event_hooks

    async def collect(self, as_of: datetime) -> MacroProviderResult:
        result = MacroProviderResult(provider=self.name)
        if not self.settings.ecos_api_key:
            result.warnings.append("ECOS_API_KEY is not configured")
            return result

        url = f"https://ecos.bok.or.kr/api/KeyStatisticList/{self.settings.ecos_api_key}/json/kr/1/100"
        try:
            async with httpx.AsyncClient(
                timeout=self.settings.macro_provider_timeout_seconds,
                transport=self.transport, event_hooks=self.event_hooks,
            ) as client:
                response = await client.get(url)
                response.raise_for_status()
                retrieved_at = self.clock()
            rows = response.json().get("KeyStatisticList", {}).get("row", [])
            for series_code, category in KEY_STAT_FILTERS.values():
                matches = [item for item in rows if item.get("KEYSTAT_NAME") in KEY_STAT_NAMES[series_code]]
                if len(matches) != 1:
                    if not matches and series_code in {"KR_GOVT_3Y", "KR_GOVT_5Y", "KR_CORP_3Y_AA_MINUS"}:
                        continue
                    result.warnings.append(f"{series_code}: missing_or_ambiguous_key_statistic")
                    continue
                row = matches[0]
                try:
                    if category == "rates" and row.get("UNIT_NAME") not in {"%", "percent"}:
                        raise ValueError("unexpected_ecos_rate_unit")
                    value = float(str(row["DATA_VALUE"]).replace(",", ""))
                    if not isfinite(value):
                        raise ValueError("nonfinite_source_value")
                    temporal = publication_context(provider=self.name, series=series_code,
                        period=row.get("CYCLE"), query_as_of=as_of, retrieved_at=retrieved_at,
                        response_bytes=response.content, cadence="source_period",
                        latest_verified=True, daily_required=series_code in {"USDKRW", "KR_CORP_3Y_AA_MINUS"})
                except ValueError:
                    result.warnings.append(f"{series_code}: source_observation_period_unavailable")
                    continue
                result.observations.append(
                    CollectedObservation(
                        series_code=series_code,
                        category=category,
                        observed_at=observed_timestamp(temporal),
                        value=value,
                        unit=str(row.get("UNIT_NAME") or "") or None,
                        frequency=temporal["observation_precision"],
                        source_url="https://ecos.bok.or.kr/",
                        raw_payload={"name": row.get("KEYSTAT_NAME"), "source_period": row.get("CYCLE"),
                                     "raw_cycle": row.get("CYCLE"), "source_row": row,
                                     "publication_context": temporal},
                    )
                )
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            result.warnings.append(f"KeyStatisticList: {type(exc).__name__}")
        if self.daily_fx:
            from app.macro.providers.ecos_daily_fx import daily_fx_requests, parse_daily_fx
            async with httpx.AsyncClient(timeout=self.settings.macro_provider_timeout_seconds,
                                         transport=self.transport, event_hooks=self.event_hooks) as client:
                for series, request in daily_fx_requests(as_of, self.settings.ecos_api_key, self.daily_fx):
                    try:
                        response = await client.send(request)
                        response.raise_for_status()
                        observations = parse_daily_fx(response, series=series, as_of=as_of,
                                                      retrieved_at=self.clock())
                        result.observations.extend(observations)
                        if not observations:
                            result.warnings.append(f'{series}: source_observation_unavailable')
                    except (httpx.HTTPError, KeyError, TypeError, ValueError, OverflowError) as exc:
                        result.warnings.append(f'{series}: {type(exc).__name__}')
        return result
