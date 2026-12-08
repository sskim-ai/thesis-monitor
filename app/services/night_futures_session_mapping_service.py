from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import exchange_calendars as exchange_calendar

NIGHT_FUTURES_SESSION_DATE_CONTRACT = "night-futures-session-date-v2"
US_MORNING_NIGHT_REFERENCE_DATE_CONTRACT = (
    "us-morning-night-reference-date-v4-end-date"
)
KST = ZoneInfo("Asia/Seoul")
NIGHT_SESSION_COMPLETION_TIME = time(6, 0)
NIGHT_SESSION_START_TIME = time(18, 0)
KIS_NIGHT_DATE_CONVENTION = "completed_session_start_date"
KRX_INDEPENDENT_NIGHT_OPENED = date(2025, 6, 9)
KRX_STANDARD_CASH_HOURS = (time(9), time(15, 30))


@dataclass(frozen=True)
class NightFuturesSessionMapping:
    contract: str
    observation_time_kst: datetime
    us_regular_session_date: date | None
    krx_regular_business_date: date
    night_session_business_date: date
    provider_night_bas_dd: date
    provider_date_convention: str
    ui_session_start_date: date
    session_clock_finality: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @property
    def starts_at(self) -> datetime:
        return datetime.combine(self.ui_session_start_date, NIGHT_SESSION_START_TIME, KST)

    @property
    def ends_at(self) -> datetime:
        return datetime.combine(self.night_session_business_date, NIGHT_SESSION_COMPLETION_TIME, KST)

    @property
    def regular_reference_date(self) -> date:
        return self.krx_regular_business_date


def krx_cash_session_hours(value: date) -> tuple[time, time] | None:
    try:
        calendar = exchange_calendar.get_calendar("XKRX")
        session = calendar.date_to_session(value)
        opened = calendar.session_open(session).to_pydatetime().astimezone(KST)
        closed = calendar.session_close(session).to_pydatetime().astimezone(KST)
        return opened.time(), closed.time()
    except (ValueError, IndexError, TypeError):
        return None


def kis_night_session_for_raw_date(
    provider_date: date, observation_time: datetime,
) -> NightFuturesSessionMapping | None:
    if (
        observation_time.utcoffset() is None
        or provider_date < KRX_INDEPENDENT_NIGHT_OPENED
        or krx_cash_session_hours(provider_date) != KRX_STANDARD_CASH_HOURS
    ):
        return None
    end_date = provider_date + timedelta(days=1)
    if observation_time < datetime.combine(end_date, NIGHT_SESSION_COMPLETION_TIME, KST):
        return None
    return NightFuturesSessionMapping(
        contract=NIGHT_FUTURES_SESSION_DATE_CONTRACT,
        observation_time_kst=observation_time.astimezone(KST),
        us_regular_session_date=None,
        krx_regular_business_date=provider_date,
        night_session_business_date=end_date,
        provider_night_bas_dd=provider_date,
        provider_date_convention=KIS_NIGHT_DATE_CONVENTION,
        ui_session_start_date=provider_date,
        session_clock_finality="COMPLETED_BY_06_00_KST",
    )


@dataclass(frozen=True)
class UsMorningNightReferenceDate:
    contract: str
    observation_time_kst: datetime
    us_regular_session_date: date | None
    expected_reference_date: date
    exchange_calendar: str
    reference_rule: str
    session_clock_finality: str
    night_trade_date: date
    regular_reference_date: date

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def resolve_us_morning_night_reference_date(
    observation_time: datetime,
    *,
    us_regular_session_date: date | None = None,
    max_lookback_days: int = 20,
) -> UsMorningNightReferenceDate | None:
    """Keep the KRX night end date separate from its preceding DAY baseline."""
    observation_kst = (
        observation_time.replace(tzinfo=KST)
        if observation_time.tzinfo is None
        else observation_time.astimezone(KST)
    )
    mapping = map_latest_completed_krx_night_session(
        observation_kst, us_regular_session_date=us_regular_session_date,
        max_lookback_days=max_lookback_days,
    )
    if mapping is not None:
        return UsMorningNightReferenceDate(
            contract=US_MORNING_NIGHT_REFERENCE_DATE_CONTRACT,
            observation_time_kst=observation_kst,
            us_regular_session_date=us_regular_session_date,
            expected_reference_date=mapping.provider_night_bas_dd,
            exchange_calendar="XKRX",
            reference_rule="KRX_night_trade_date_is_end_date_DAY_baseline_is_start_date",
            session_clock_finality=(
                "FINAL_BY_06_00_KST"
                if observation_kst.timetz().replace(tzinfo=None) >= NIGHT_SESSION_COMPLETION_TIME
                else "BEFORE_06_00_KST"
            ),
            night_trade_date=mapping.provider_night_bas_dd,
            regular_reference_date=mapping.krx_regular_business_date,
        )
    return None


def classify_provider_reference_date(
    provider_raw_bas_dd: date | None,
    expected_reference_date: date | None,
) -> str:
    if provider_raw_bas_dd is None or expected_reference_date is None:
        return "UNVERIFIED"
    if provider_raw_bas_dd == expected_reference_date:
        return "DATE_MATCH"
    if provider_raw_bas_dd < expected_reference_date:
        return "STALE_PRIOR_REFERENCE"
    return "UNEXPECTED_FUTURE_REFERENCE"


def map_latest_completed_krx_night_session(
    observation_time: datetime,
    *,
    us_regular_session_date: date | None = None,
    max_lookback_days: int = 10,
) -> NightFuturesSessionMapping | None:
    observation_kst = (
        observation_time.replace(tzinfo=KST)
        if observation_time.tzinfo is None
        else observation_time.astimezone(KST)
    )
    latest_possible_end = observation_kst.date()
    if observation_kst.timetz().replace(tzinfo=None) < NIGHT_SESSION_COMPLETION_TIME:
        latest_possible_end -= timedelta(days=1)
    try:
        calendar = exchange_calendar.get_calendar("XKRX")
        for days_back in range(max_lookback_days):
            provider_end_date = latest_possible_end - timedelta(days=days_back)
            regular_business_date = provider_end_date - timedelta(days=1)
            if not calendar.is_session(regular_business_date):
                continue
            return NightFuturesSessionMapping(
                contract=NIGHT_FUTURES_SESSION_DATE_CONTRACT,
                observation_time_kst=observation_kst,
                us_regular_session_date=us_regular_session_date,
                krx_regular_business_date=regular_business_date,
                night_session_business_date=provider_end_date,
                provider_night_bas_dd=provider_end_date,
                provider_date_convention="completed_session_end_date",
                ui_session_start_date=regular_business_date,
                session_clock_finality="COMPLETED_BY_06_00_KST",
            )
    except (ValueError, IndexError, TypeError):
        return None
    return None


def map_latest_completed_kis_night_session(observation_time: datetime) -> NightFuturesSessionMapping | None:
    """Hold an unproved special derivatives schedule without substituting an older night."""
    latest = map_latest_completed_krx_night_session(observation_time)
    if latest and kis_night_session_for_raw_date(latest.ui_session_start_date, observation_time):
        return latest
    return None
