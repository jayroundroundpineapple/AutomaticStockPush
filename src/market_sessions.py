"""Last completed cash session. Dates are local to the listing exchange."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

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


def is_trading_day(market: str, now: datetime) -> bool:
    """Return True if the exchange is scheduled to trade on `now`'s local calendar date."""
    mkt = str(market or "").strip().upper()
    local = now.astimezone(ZoneInfo("Asia/Shanghai" if mkt == "CN" else "America/New_York"))
    day = local.date()
    if day.weekday() >= 5:
        return False
    return day.strftime("%m-%d") not in _CLOSED.get(mkt, {}).get(day.year, "").split()


def latest_close_day(market: str, now: datetime) -> str:
    local = now.astimezone(ZoneInfo("Asia/Shanghai" if market == "CN" else "America/New_York"))
    day = local.date()
    hour = 15 if market == "CN" else (13 if day.isoformat() in _EARLY else 16)
    if local.hour < hour:
        day -= timedelta(days=1)
    # For a year with no published calendar yet, require fresh data for the
    # last weekday. A market holiday may delay an alert, but never consumes a tier.
    while day.weekday() >= 5 or day.strftime("%m-%d") in _CLOSED[market].get(day.year, "").split():
        day -= timedelta(days=1)
    return day.isoformat()
