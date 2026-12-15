"""The NYSE session at an instant: which market data is current, and its labels.

The markets briefing source used to pick pre-market futures or the close from
``hour < 12`` on the reader's clock, which only matches the market in US time
(ISSUE-1308). The phase comes from here instead, on the exchange's own clock;
the reader's zone is used only to display the as-of time.

The phase is the regular session's, 09:30 to 16:00 ET. Since 6 December 2026
the exchanges also run an overnight session (23/5), but the official close is
still 16:00 and the indices are calculated in the regular session only, so
outside it the futures are the live reading.

The calendar is the NYSE's standing rules: the ten full-day holidays with
their weekend observance, and the 13:00 early closes (3 July, the day after
Thanksgiving, Christmas Eve). One-off closures, such as a national day of
mourning, are not known here; on such a day the source reports the session as
open and labels the prices intraday, never as a close.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

NYSE_TZ = ZoneInfo("America/New_York")
OPEN = time(9, 30)
CLOSE = time(16, 0)
EARLY_CLOSE = time(13, 0)
# CME settles the equity index futures at 16:00 ET; Globex trades on to 17:00.
SETTLEMENT = time(16, 0)

PRE_OPEN = "pre_open"
OPEN_PHASE = "open"
CLOSED = "closed"


@dataclass(frozen=True)
class MarketSession:
    phase: str  # PRE_OPEN, OPEN_PHASE or CLOSED
    now_et: datetime
    last_close: date  # the most recent session that has finished
    futures_open: bool


def _easter(year: int) -> date:
    """Gregorian Easter Sunday (the anonymous Gregorian algorithm)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return date(year, month, day + 1)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    following = date(year + (month == 12), month % 12 + 1, 1)
    last = following - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _observed(day: date) -> date:
    if day.weekday() == 5:
        return day - timedelta(days=1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


def nyse_holidays(year: int) -> set[date]:
    """The full-day NYSE holidays that fall in ``year``."""
    days = {
        _nth_weekday(year, 1, 0, 3),  # Martin Luther King Jr. Day
        _nth_weekday(year, 2, 0, 3),  # Washington's Birthday
        _easter(year) - timedelta(days=2),  # Good Friday
        _last_weekday(year, 5, 0),  # Memorial Day
        _observed(date(year, 7, 4)),
        _nth_weekday(year, 9, 0, 1),  # Labor Day
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving
        _observed(date(year, 12, 25)),
    }
    if year >= 2022:
        days.add(_observed(date(year, 6, 19)))
    # A Saturday New Year's Day is not moved back into the old year.
    new_year = date(year, 1, 1)
    if new_year.weekday() != 5:
        days.add(_observed(new_year))
    return {d for d in days if d.year == year}


def is_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in nyse_holidays(day.year)


def close_time(day: date) -> time:
    """The close on a trading day. 3 July and 24 December that fall on a Friday
    are holidays themselves (the observed 4th and 25th), so never reach here."""
    if day == _nth_weekday(day.year, 11, 3, 4) + timedelta(days=1):
        return EARLY_CLOSE
    if (day.month, day.day) in ((7, 3), (12, 24)):
        return EARLY_CLOSE
    return CLOSE


def previous_trading_day(day: date) -> date:
    day -= timedelta(days=1)
    while not is_trading_day(day):
        day -= timedelta(days=1)
    return day


def _globex_open(now_et: datetime) -> bool:
    """CME equity index futures: Sunday 18:00 to Friday 17:00 ET, halted 17:00-18:00.

    Holiday schedules are not modelled; on a US holiday Globex usually trades
    a shortened session, so treating it as open only costs a stale quote.
    """
    weekday, hour = now_et.weekday(), now_et.hour
    if weekday == 5:
        return False
    if weekday == 6:
        return hour >= 18
    if weekday == 4 and hour >= 17:
        return False
    return hour != 17


def session_at(instant: datetime) -> MarketSession:
    """The NYSE phase at ``instant`` (aware; a naive value is read as UTC)."""
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    now_et = instant.astimezone(NYSE_TZ)
    today = now_et.date()
    clock = now_et.time()
    futures_open = _globex_open(now_et)
    if is_trading_day(today):
        if clock < OPEN:
            return MarketSession(PRE_OPEN, now_et, previous_trading_day(today), futures_open)
        if clock < close_time(today):
            return MarketSession(OPEN_PHASE, now_et, previous_trading_day(today), futures_open)
        return MarketSession(CLOSED, now_et, today, futures_open)
    return MarketSession(CLOSED, now_et, previous_trading_day(today), futures_open)


def last_settlement(instant: datetime) -> datetime:
    """The latest weekday 16:00 ET at or before ``instant``, in ET.

    A futures quote's change is measured from here. CME holidays are not
    skipped: on one, the baseline is the last trade before it, which is the
    settlement that held.
    """
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    now_et = instant.astimezone(NYSE_TZ)
    day = now_et.date()
    if now_et.time() < SETTLEMENT:
        day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return datetime.combine(day, SETTLEMENT, tzinfo=NYSE_TZ)


def _clock(instant: datetime) -> str:
    hour = instant.strftime("%I").lstrip("0")
    return f"{hour}:{instant.strftime('%M')}{instant.strftime('%p').lower()}"


def clock_label(instant: datetime, reader_tz: str | None = None) -> str:
    """``9:30am ET``, plus the reader's own clock when it differs from ET."""
    instant = instant.astimezone(NYSE_TZ)
    label = f"{_clock(instant)} ET"
    if not reader_tz:
        return label
    try:
        zone = ZoneInfo(reader_tz)
    except Exception:  # noqa: BLE001 — an unknown zone name only loses the second clock
        return label
    local = instant.astimezone(zone)
    if local.utcoffset() == instant.utcoffset():
        return label
    return f"{label} / {_clock(local)} {local.strftime('%Z')}"


def as_of_label(session: MarketSession, reader_tz: str | None = None) -> str:
    return clock_label(session.now_et, reader_tz)


def settlement_label(settled: datetime) -> str:
    """``Mon 4:00pm ET``."""
    settled = settled.astimezone(NYSE_TZ)
    return f"{settled.strftime('%a')} {_clock(settled)} ET"


def session_date_label(day: date) -> str:
    """``Mon 14 Dec``."""
    return f"{day.strftime('%a')} {day.day} {day.strftime('%b')}"
