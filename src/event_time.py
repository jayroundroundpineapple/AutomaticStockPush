"""Describe only the time precision supported by the primary evidence."""

from datetime import date, datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from src.analyzer import SmartSignal


def market_day(value: object) -> str:
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError:
        return ""


def disclosure_time(date_value: str, timestamp: str = "") -> str:
    if timestamp:
        try:
            dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            if dt.tzinfo:
                return dt.astimezone(ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H:%M:%S %Z")
        except ValueError:
            pass
    return market_day(date_value) or "未披露"


def describe_time(sig: "SmartSignal") -> str:
    day = market_day(sig.event_date) or "未披露"
    disclosed = disclosure_time(sig.filing_date, sig.filing_at)
    if sig.filing_time_kind == "feed_update":
        filing = f"SEC 动态更新 {disclosed}"
    elif sig.filing_at:
        filing = f"SEC 申报日 {market_day(sig.filing_date) or '未知'}｜EDGAR 受理 {disclosed}"
    else:
        filing = f"SEC 披露日 {disclosed}"
    if sig.source == "FORM4":
        return f"{sig.action_label or '交易'}日 {day}（具体时刻未披露）｜{filing}"
    if sig.source == "FORM144":
        return f"拟售日 {sig.event_date or '未披露'}｜实际成交待确认｜{filing}"
    if sig.source in {"CLUSTER_BUY", "CLUSTER_SELL"}:
        return f"涉及交易日 {sig.period_start or day} 至 {day}（具体时刻未披露）｜最近{filing}"
    if sig.source in {"ETF_DIFF", "ETF_CONSENSUS", "ANT_RADAR"}:
        return f"持仓快照 {sig.period_start or '上期日期未知'} 至 {day}｜逐笔买卖时间未知"
    if sig.source == "FORM13F":
        return f"报告期末 {day}｜逐笔买卖时间未知｜{filing}"
    if sig.source in {"SC13D", "SC13G", "SC13_CONSENSUS"}:
        event = f"权益披露触发日 {day}｜" if day != "未披露" else ""
        return f"{event}{filing}｜逐笔买卖时间未知"
    if sig.source == "FORM8K":
        return filing
    label = "预定日期" if sig.source in {"MACRO_CAL", "EARNINGS_CAL"} else "数据截至"
    return f"{label} {day}"
