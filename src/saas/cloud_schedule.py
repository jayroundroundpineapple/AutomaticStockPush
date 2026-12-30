"""Select SaaS jobs for a cloud timer's actual start time. The caller handles deduplication."""
from datetime import datetime, timedelta, timezone

from src.market_sessions import ZONES, session_intervals

Task = tuple[str, ...]


def _task(market: str, mode: str, *options: str) -> Task:
    return ("--market", market, "--mode", mode, *options)


def _after_close_scan(market: str, now: datetime, close: datetime) -> bool:
    """Keep after-hours filing scans on their cadence, independent of receipt retries."""
    if now < close:
        return False
    minute = now.hour * 60 + now.minute
    elapsed = (now - close) // timedelta(minutes=1)
    if market == "us":
        return minute <= 20 * 60 and elapsed % 10 < 5
    if elapsed < 5 or 10 <= elapsed < 15:
        return True
    return 18 * 60 <= minute <= 21 * 60 + 30 and minute % 30 < 5


def _session_tasks(market: str, now: datetime, spans: list[tuple[datetime, datetime]]) -> list[Task]:
    if not spans:
        return []
    opening, close = spans[0][0], spans[-1][1]
    tasks = []
    if opening - timedelta(minutes=15) <= now < opening:
        tasks.append(_task("dca", "brief", "--session", market, "--slot", "pre_open"))
    if any(start <= now < end for start, end in spans) or _after_close_scan(market, now, close):
        tasks.append(_task(market, "intraday"))
    if close + timedelta(minutes=30) <= now < close + timedelta(hours=2):
        tasks.append(_task("dca", "brief", "--session", market, "--slot", "post_close"))
    if close + timedelta(minutes=5) <= now < close + timedelta(hours=2):
        tasks.append(_task(market, "receipt", "--kind", "close_" + market))
    return tasks


def due_tasks(now: datetime) -> list[Task]:
    """Return all eligible CLI argument tuples; a naive datetime denotes UTC.

    A timer may invoke this repeatedly within a window. Pre-open jobs expire at
    the bell. The other fixed-time jobs allow later ticks to catch up, with an
    upper bound that keeps a missed run from turning into the next session's job.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        now = now.replace(tzinfo=timezone.utc)
    cn = now.astimezone(ZONES["CN"])
    us = now.astimezone(ZONES["US"])
    cn_spans = session_intervals("CN", cn.date())
    us_spans = session_intervals("US", us.date())
    tasks = _session_tasks("cn", cn, cn_spans) + _session_tasks("us", us, us_spans)
    minute = cn.hour * 60 + cn.minute
    weekday = cn.weekday()

    # News and policy confirmations also run on weekdays when the exchange is closed.
    if weekday < 5:
        if 9 * 60 <= minute <= 15 * 60 + 30 or 18 * 60 <= minute <= 21 * 60 + 30:
            tasks.append(_task("policy", "policy"))
        if 15 * 60 + 40 <= minute <= 16 * 60 + 30:
            tasks.append(_task("cn", "receipt", "--kind", "policy_day"))
        if 21 * 60 + 40 <= minute <= 22 * 60 + 30:
            tasks.append(_task("cn", "receipt", "--kind", "policy_night"))

    # During these Shanghai morning windows New York is on the previous date.
    # Require an actual US close so a holiday cannot replay an older close.
    if us_spans and us_spans[-1][1] <= now:
        if 8 * 60 + 30 <= minute < 10 * 60 + 30:
            tasks.append(_task("dca", "trigger", "--session", "us"))
        if 9 * 60 + 45 <= minute < 11 * 60 + 45:
            tasks.append(_task("us", "daily"))

    if 15 * 60 + 35 <= minute < 17 * 60 + 35:
        if weekday == 0:
            # The Monday world-index report also covers US benchmarks on CN holidays.
            tasks.append(_task("dca", "weekly"))
        elif cn_spans and cn_spans[-1][1] <= now:
            tasks.append(_task("dca", "trigger", "--session", "cn"))
    if cn_spans and cn_spans[-1][1] <= now and 17 * 60 + 45 <= minute < 19 * 60 + 45:
        tasks.append(_task("cn", "daily"))
    if weekday == 4 and 18 * 60 + 10 <= minute < 20 * 60 + 10:
        # Publish a shortened trading week even if its Friday is a holiday.
        if any(session_intervals("CN", cn.date() - timedelta(days=days)) for days in range(5)):
            tasks.append(_task("cn", "weekly"))
    return tasks
