"""Last completed cash session. Dates are local to the listing exchange."""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo
from functools import lru_cache
import json
import os
from pathlib import Path

# https://www.sse.com.cn/disclosure/dealinstruc/closed/
# https://www.nyse.com/trade/hours-calendars
_CLOSED = {
    "CN": {
        2026: "01-01 01-02 02-16 02-17 02-18 02-19 02-20 02-23 04-06 05-01 05-04 05-05 06-19 09-25 10-01 10-02 10-05 10-06 10-07",
    },
    "US": {
        2026: "01-01 01-19 02-16 04-03 05-25 06-19 07-03 09-07 11-26 12-25",
        2027: "01-01 01-18 02-15 03-26 05-31 06-18 07-05 09-06 11-25 12-24",
        2028: "01-17 02-21 04-14 05-29 06-19 07-04 09-04 11-23 12-25",
    },
}
_EARLY = {"2026-11-27", "2026-12-24", "2027-11-26", "2028-07-03", "2028-11-24"}


ZONES = {"US": ZoneInfo("America/New_York"), "CN": ZoneInfo("Asia/Shanghai")}


def load_calendar(path: Path) -> dict:
    """Read complete exchange-year declarations, e.g.
    {"version":1,"markets":{"CN":{"2030":{"source":"official release reference",
    "closed":["2030-01-01"],"early_closes":{}}}}}. Dates in the example are illustrative.
    A declaration replaces that full exchange-year. Restart running workers after importing.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("version") != 1 or not isinstance(data.get("markets"), dict):
        raise ValueError("交易日历需要 version=1 及 markets")
    result = {}
    for market, years in data["markets"].items():
        if market not in ZONES or not isinstance(years, dict):
            raise ValueError("交易日历市场无效")
        for key, record in years.items():
            year = int(key)
            closed = record.get("closed")
            early = record.get("early_closes", {})
            if not record.get("source", "").strip() or not isinstance(closed, list) or not isinstance(early, dict):
                raise ValueError(f"{market}/{year} 缺少来源或完整休市表")
            for raw in [*closed, *early]:
                if date.fromisoformat(raw).year != year:
                    raise ValueError(f"{market}/{year} 日期跨年")
            early_times = {k: time.fromisoformat(v) for k, v in early.items()}
            if set(closed) & set(early_times) or any(
                not (time(9, 30) < end < (time(15) if market == "CN" else time(16)))
                for end in early_times.values()
            ):
                raise ValueError(f"{market}/{year} 提前收盘时间无效")
            result[market, year] = (set(closed), early_times)
    return result


@lru_cache(maxsize=1)
def _calendar():
    calendars = {(mkt, year): ({f"{year}-{d}" for d in days.split()}, {})
                 for mkt, years in _CLOSED.items() for year, days in years.items()}
    for key in _EARLY:
        calendars["US", int(key[:4])][1][key] = time(13)
    explicit = os.environ.get("AUTOPUSH_MARKET_CALENDAR")
    path = Path(explicit) if explicit else Path(__file__).resolve().parents[1] / "config" / "market_sessions.json"
    if explicit or path.is_file():
        calendars.update(load_calendar(path))
    return calendars


def calendar_known(market: str, day: date) -> bool:
    return (market.upper(), day.year) in _calendar()


def session_intervals(market: str, day: date) -> list[tuple[datetime, datetime]]:
    mkt = market.upper()
    spec = _calendar().get((mkt, day.year))
    if spec is None or day.weekday() >= 5 or day.isoformat() in spec[0]:
        return []
    spans = [(time(9, 30), time(11, 30)), (time(13), time(15))] if mkt == "CN" else [(time(9, 30), time(16))]
    end = spec[1].get(day.isoformat(), spans[-1][1])
    return [(datetime.combine(day, a, ZONES[mkt]), datetime.combine(day, min(b, end), ZONES[mkt]))
            for a, b in spans if a < end]


def is_trading_day(market: str, now: datetime) -> bool:
    mkt = market.upper()
    return mkt in ZONES and bool(session_intervals(mkt, now.astimezone(ZONES[mkt]).date()))


def current_session(market: str, now: datetime) -> str:
    mkt = market.upper()
    if mkt not in ZONES or not calendar_known(mkt, now.astimezone(ZONES[mkt]).date()):
        return "calendar_unknown"
    return "open" if any(a <= now <= b for a, b in session_intervals(mkt, now.astimezone(ZONES[mkt]).date())) else "closed"


def latest_close_day(market: str, now: datetime) -> str:
    mkt = market.upper()
    if mkt not in ZONES:
        return ""
    day = now.astimezone(ZONES[mkt]).date()
    while calendar_known(mkt, day):
        spans = session_intervals(mkt, day)
        if spans and spans[-1][1] <= now:
            return day.isoformat()
        day -= timedelta(days=1)
    return ""


def trading_minutes_after(market: str, start: datetime, minutes: int) -> datetime | None:
    mkt = market.upper()
    remaining = timedelta(minutes=max(0, minutes))
    day = start.astimezone(ZONES[mkt]).date()
    while calendar_known(mkt, day):
        for begin, end in session_intervals(mkt, day):
            cursor = max(start, begin)
            if cursor < end:
                if remaining <= end - cursor:
                    return cursor + remaining
                remaining -= end - cursor
        day += timedelta(days=1)
    return None


def quote_is_current(market: str, stamp: datetime | None, now: datetime, max_age: float, *, closing: bool = False) -> bool:
    mkt = market.upper()
    if stamp is None or stamp > now or mkt not in ZONES:
        return False
    quoted = stamp.astimezone(ZONES[mkt])
    intervals = session_intervals(mkt, quoted.date())
    if closing:
        return bool(intervals and latest_close_day(mkt, now) == quoted.date().isoformat() and intervals[-1][1] <= quoted < intervals[-1][1] + timedelta(minutes=1))
    return any(a <= quoted <= now <= b for a, b in intervals) and (now - stamp).total_seconds() <= 60 * max_age
