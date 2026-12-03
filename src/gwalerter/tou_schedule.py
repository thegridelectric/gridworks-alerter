"""Reading the residential.tou.tariff a house's layout states: the window of
a period that covers a moment, and so the period the moment is billed in.

A moment at local wall-clock t is in the period whose window covers t on
the day t falls on, where a holiday takes the windows of HolidayReadAs, and
in OffPeak when none does. A holiday is a rule resolved in t's year and
shifted by HolidayObservance. The scada reads its tariff the same way, so
the two have one answer to "is it on-peak".
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import NamedTuple
from zoneinfo import ZoneInfo

from gwalerter.sema.enums import DayOfWeek, HolidayObservance, TouPeriod
from gwalerter.sema.types import GregorianHoliday, ResidentialTouTariff, TouWindow

DAY_NAMES = DayOfWeek.values()
SATURDAY = DAY_NAMES.index("Saturday")
SUNDAY = DAY_NAMES.index("Sunday")
LAST_OCCURRENCE = 5


class Window(NamedTuple):
    """One occurrence of a tariff window, as aware datetimes in the tariff's zone."""

    start: datetime
    end: datetime


def holiday_date(holiday: GregorianHoliday, year: int) -> date:
    """The date the rule names in `year`, before the observance shift: a fixed
    month-day, or the ordinal weekday of a month, the fifth being the last."""
    if holiday.month_day is not None:
        month, day = (int(p) for p in holiday.month_day.split("-"))
        return date(year, month, day)
    assert holiday.month is not None
    assert holiday.weekday is not None
    assert holiday.ordinal is not None
    first = date(year, holiday.month, 1)
    offset = (DAY_NAMES.index(str(holiday.weekday)) - first.weekday()) % 7
    day = 1 + offset + 7 * (holiday.ordinal - 1)
    next_month = date(year + (holiday.month == 12), holiday.month % 12 + 1, 1)
    days_in_month = (next_month - first).days
    if holiday.ordinal == LAST_OCCURRENCE:
        while day + 7 <= days_in_month:
            day += 7
        while day > days_in_month:
            day -= 7
    return date(year, holiday.month, day)


def observed(d: date, observance: HolidayObservance) -> date:
    """The date a holiday is billed on, after the tariff's weekend shift. An
    Unknown observance shifts nothing."""
    if observance is HolidayObservance.SundayToMonday and d.weekday() == SUNDAY:
        return d + timedelta(days=1)
    if observance is HolidayObservance.SaturdayToFridaySundayToMonday:
        if d.weekday() == SUNDAY:
            return d + timedelta(days=1)
        if d.weekday() == SATURDAY:
            return d - timedelta(days=1)
    return d


def holidays_in(tariff: ResidentialTouTariff, year: int) -> set[date]:
    """The dates `year` bills as holidays, after the observance shift."""
    return {
        observed(holiday_date(h, year), tariff.holiday_observance)
        for h in tariff.holidays
    }


def schedule_day(tariff: ResidentialTouTariff, d: date) -> str:
    """The day of the week whose windows apply on `d`: HolidayReadAs on a
    holiday. The observance shift can move a holiday across the year end
    (a Saturday New Year's Day billed on the Friday before), so the years on
    either side of `d` count too."""
    holidays = set().union(
        *(holidays_in(tariff, y) for y in (d.year - 1, d.year, d.year + 1))
    )
    if d in holidays:
        return str(tariff.holiday_read_as)
    return DAY_NAMES[d.weekday()]


def in_tariff_zone(tariff: ResidentialTouTariff, at: datetime) -> datetime:
    return at.astimezone(ZoneInfo(tariff.timezone_str))


def covers(window: TouWindow, hh_mm: str) -> bool:
    """Start inclusive, End exclusive."""
    return window.start <= hh_mm < window.end


def window_on(tariff: ResidentialTouTariff, window: TouWindow, d: date) -> Window:
    zone = ZoneInfo(tariff.timezone_str)
    return Window(
        datetime.combine(d, time.fromisoformat(window.start), tzinfo=zone),
        datetime.combine(d, time.fromisoformat(window.end), tzinfo=zone),
    )


def window_at(
    tariff: ResidentialTouTariff, at: datetime, period: TouPeriod
) -> Window | None:
    """The occurrence of a window of `period` that covers the aware moment
    `at`; None when `at` is outside every window of the period."""
    local = in_tariff_zone(tariff, at)
    day = schedule_day(tariff, local.date())
    hh_mm = local.strftime("%H:%M")
    for schedule in tariff.periods:
        if schedule.period is not period:
            continue
        for w in schedule.windows:
            if day in [str(d) for d in w.days] and covers(w, hh_mm):
                return window_on(tariff, w, local.date())
    return None


def period_at(tariff: ResidentialTouTariff, at: datetime) -> TouPeriod:
    """The period the aware moment `at` is billed in."""
    for schedule in tariff.periods:
        if schedule.period is not TouPeriod.OffPeak and window_at(
            tariff, at, schedule.period
        ):
            return schedule.period
    return TouPeriod.OffPeak
